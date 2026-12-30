"""A weekly settlement cannot be played again on its projected calendar day."""

from copy import deepcopy

import pytest

from config.feature_flags import reset_features, set_feature
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.game.daily_timeline import legacy_position_day_index, migrate_legacy_state
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.story_edit import story_source_digest
from tests import test_regeneration_receipts as receipts
from tests.story_commit_fixture import ORIGINAL, PROSE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, db_engine, snapshots  # noqa: F401
from tests.test_weekly_settled_slot import store

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipts.provider


@pytest.fixture(autouse=True)
def calendar():
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("daily_timeline_v2", True)
    set_feature("daily_recommended_prefetch", False)
    try:
        yield
    finally:
        reset_features()


def commit_mirror(raw, field, *, week=0, turn=0):
    key = "choice" if field == "decision_history" else "choice_text"
    raw[field] = [{"week": week, "round": turn, "status": "committed", key: "返回", "story": ORIGINAL}]


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("weekly", [True, False])
@pytest.mark.parametrize("route", ["choice", "choice-sync", "event", "event-sync", "regenerate", "regenerate-stream"])
async def test_current_weekly_mirror_cannot_reopen_in_calendar(provider, weekly, field, route):
    calls, _, _ = provider
    with receipts.game_session(False, current=True, revision=1) as (game, user, _):
        raw = snapshots(game)[-1]
        raw.update(week="01", current_round="2.0")
        commit_mirror(raw, field, week=1, turn=2)
        store(game, raw if weekly else migrate_legacy_state(raw))
        session_store.remove(game, user)
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            response = await api.get(url)
            assert response.status_code == 200
            loop = session_store.get(game, user).game_loop
            assert loop.player_state.timeline["day_index"] == legacy_position_day_index(1, 2)
            event = loop.current_event
            headers = {"X-Story-Source-SHA256": story_source_digest(event, None)} if event else {}
            data = {"event_id": "tower", "revision": 1, "option_index": 0}
            response = (
                await api.get(url + "/" + route, headers=headers)
                if route in ("event", "regenerate-stream")
                else await api.post(url + "/" + route, json=data if route.startswith("choice") else {}, headers=headers)
            )
            loop._daily_postprocessor.shutdown(wait=True)
            assert response.status_code == 409 or "event: error" in response.text
            assert "event: story" not in response.text and "event: complete" not in response.text
            assert not calls and snapshots(game) == before


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["same", "blank", "withdrawn", "later", "unrelated", "plain", "moved"])
async def test_recommended_projection_only_rejects_the_original_settled_day(provider, kind, language):
    calls, _, _ = provider
    with receipts.game_session(kind == "later", current=True, revision=1, language=language) as (game, user, _):
        raw = snapshots(game)[-1]
        row = {"week": 0, "round": 0, "choice_text": "出门", "event_id": "old", "story": PROSE}
        if kind == "blank":
            row["choice_text"] = " "
        if kind == "withdrawn":
            row["status"] = "superseded"
        if kind == "unrelated":
            row.update(round=1)
        raw["decision_history"] = [] if kind == "plain" else [row]
        if kind == "moved":
            raw = migrate_legacy_state(raw)
            from src.game.daily_timeline import build_daily_timeline

            raw["timeline"] = build_daily_timeline(start_date=raw["timeline"]["start_date"], day_index=1)
            raw["current_event_data"]["story_date"] = raw["timeline"]["current_date"]
        store(game, raw)
        session_store.remove(game, user)
        async with client(user) as api:
            assert (await api.get(f"/api/games/{game}")).status_code == 200
            loop = session_store.get(game, user).game_loop
            state, event = loop.player_state, loop.current_event
            before = deepcopy(state.to_dict())
            if kind == "same":
                with pytest.raises(ValueError, match="stale_event_revision"):
                    project_daily_choice(state, event, option_index=0)
            else:
                projected = project_daily_choice(state, event, option_index=0)
                assert projected.state.timeline["day_index"] == state.timeline["day_index"] + 1
            assert not calls and state.to_dict() == before


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("field", ["decision_history", "story_history"])
async def test_projected_choice_rechecks_committed_mirrors_before_charging(provider, language, field):
    calls, _, _ = provider
    with receipts.game_session(False, current=True, revision=1, language=language) as (game, user, _):
        raw = snapshots(game)[-1]
        session_store.remove(game, user)
        async with client(user) as api:
            url = f"/api/games/{game}"
            assert (await api.get(url)).status_code == 200
            loop = session_store.get(game, user).game_loop
            event = loop.current_event
            assert event and event.options
            commit_mirror(raw, field)
            store(game, raw)
            before = snapshots(game)
            response = await api.post(
                url + "/choice-sync", json={"event_id": "tower", "revision": 1, "option_index": 0},
                headers={"X-Story-Source-SHA256": story_source_digest(event, None)},
            )
            loop._daily_postprocessor.shutdown(wait=True)
            assert response.status_code == 409 and not calls and snapshots(game) == before


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("when", ["loaded", "before_enqueue", "before_claim", "in_flight", "clean", "later"])
async def test_prefetch_rechecks_weekly_settlement_against_storage(provider, field, when):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    from src.database.models import DailyRecommendedPrefetch, SessionLocal
    from src.game.daily_timeline import build_daily_timeline
    from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch

    calls, entered, release = provider
    set_feature("daily_recommended_tts_prefetch", False)
    with receipts.game_session(False, current=True, revision=1) as (game, user, reload_session):
        raw = migrate_legacy_state(snapshots(game)[-1])
        assert raw["scene_versions"]["pending_weekly"]
        if when == "later":
            raw["timeline"] = build_daily_timeline(start_date=raw["timeline"]["start_date"], day_index=1)
            raw["current_event_data"]["story_date"] = raw["timeline"]["current_date"]
        if when in ("later", "loaded"):
            commit_mirror(raw, field)
        store(game, raw)
        loop = reload_session().game_loop

        def settle():
            commit_mirror(raw, field)
            store(game, raw)

        if when == "before_enqueue":
            settle()
        set_feature("daily_recommended_prefetch", True)
        pending = []
        task = ensure_daily_recommended_prefetch(
            game_id=game, user_id=user, game_loop=loop, submitter=pending.append,
        )
        if when in {"loaded", "before_enqueue"}:
            assert task is None and not pending and not calls
            assert snapshots(game)[-1] == raw
            return
        assert task and len(pending) == 1
        if when == "before_claim":
            settle()
        release.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(pending[0])
            try:
                deadline = monotonic() + 10
                while not future.done() and not entered.wait(0.02):
                    assert monotonic() < deadline
                if when == "in_flight":
                    assert entered.is_set()
                    settle()
                # Only the text job runs. Never enqueue speculative media in this test.
                set_feature("daily_recommended_prefetch", False)
            finally:
                release.set()
            future.result(timeout=15)
        assert snapshots(game)[-1] == raw
        with SessionLocal() as db:
            row = db.get(DailyRecommendedPrefetch, task)
            if when in {"in_flight", "before_claim"}:
                assert row.status == "invalidated" and row.error_code == "source_mismatch"
                assert row.next_event_json is None
                assert bool(calls) == (when == "in_flight")
            else:
                assert calls and row.status == "story_ready" and row.next_event_json
