"""A weekly settlement cannot be played again on its projected calendar day."""

from copy import deepcopy

import pytest
from sqlalchemy import event as sql_event

from config.feature_flags import reset_features, set_feature
from src.ai.models import GameEvent
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.database.models import DailyRecommendedPrefetch, Game, GameState, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline, legacy_position_day_index, migrate_legacy_state
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.state import PlayerState
from src.game.story_edit import story_source_digest
from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch
from tests import test_regeneration_receipts as receipts
from tests.story_commit_fixture import OPTIONS, ORIGINAL, PROSE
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
@pytest.mark.parametrize("stream", [True, False])
async def test_answer_without_a_weekly_scene_survives_calendar_checkpoint(provider, field, stream):
    calls, _, _ = provider
    with receipts.game_session(False, current=True, revision=1) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        menu = raw.pop("current_event_data")
        raw.update(week="01", current_round="2.0")
        commit_mirror(raw, field, week=1, turn=2)
        store(game, raw)
        url = f"/api/games/{game}"
        async with client(user) as api:
            for saved in (False, True):
                loop = reload_session().game_loop
                state = loop.player_state
                assert state.timeline["day_index"] == 13 and not state.round_history
                assert loop.current_event is None and not state.scene_versions
                before = snapshots(game)
                result = await api.get(url + "/event") if stream else await api.post(url + "/event-sync")
                assert result.status_code == 409 and not calls and snapshots(game) == before
                if not saved:
                    assert get_game_db().save_game_progress(game, state)
            # Even a stale copy of the menu cannot reopen the paid slot.
            state.current_event_data = dict(menu, story_date=state.timeline["current_date"])
            assert get_game_db().save_game_progress(game, state)
            loop = reload_session().game_loop
            before = snapshots(game)
            jobs = []
            set_feature("daily_recommended_prefetch", True)
            assert ensure_daily_recommended_prefetch(
                game_id=game, user_id=user, game_loop=loop, submitter=jobs.append,
            ) is None
            result = await api.post(url + "/choice-sync", json={"event_id": "tower", "revision": 1, "option_index": 0})
            assert result.status_code == 409 and not calls and not jobs and snapshots(game) == before
            set_feature("daily_recommended_prefetch", False)
            state.timeline = build_daily_timeline(start_date=state.timeline["start_date"], day_index=14)
            state.current_event_data["story_date"] = state.timeline["current_date"]
            assert get_game_db().save_game_progress(game, state)
            reload_session()
            response = await api.post(url + "/event-sync")
            assert response.status_code == 200 and response.json() == state.current_event_data and not calls


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("previous,story", [("withdrawn", ORIGINAL), ("day:0", PROSE)], ids=["different", "same"])
async def test_migration_generated_id_does_not_prove_a_replacement(provider, saved, previous, story):
    calls, _, _ = provider
    with receipts.game_session(False) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        del raw["current_event_data"]["event_id"], raw["current_event_data"]["revision"]
        raw["decision_history"] = [
            dict(week=0, round=0, event_id=previous, status="superseded", choice="返回", story=story),
        ]
        store(game, migrate_legacy_state(raw) if saved else raw)
        loop = reload_session().game_loop
        before = snapshots(game)
        async with client(user) as api:
            result = await api.post(f"/api/games/{game}/event-sync")
            assert result.status_code == 409 and not calls and snapshots(game) == before
            with pytest.raises(ValueError, match="stale_event_revision"):
                project_daily_choice(loop.player_state, loop.current_event, option_index=0)


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("saved", [False, True], ids=["first-load", "cold-read"])
@pytest.mark.parametrize("case", ["missing_id", "original_id", "no_withdrawal"])
def test_revision_without_original_id_cannot_reverse_a_withdrawal(field, saved, case):
    menu = GameEvent(event_id="day:0", revision=2, event_description=ORIGINAL, options=OPTIONS).model_dump()
    if case != "original_id":
        del menu["event_id"]
    raw = PlayerState(current_event_data=menu, mood=50).to_dict()
    if case != "no_withdrawal":
        raw[field] = [dict(
            week=0, round=0, event_id="day:0", revision=1, status="superseded", choice="返回", story=ORIGINAL,
        )]
    with SessionLocal.begin() as db:
        db.add(Game(game_id=1, language="zh", initial_state=raw))
    repository = get_game_db()
    state = PlayerState.from_dict(repository.load_game_state(1))
    if saved:
        assert repository.save_game_progress(1, state)
        state = PlayerState.from_dict(repository.load_game_state(1))
    event = GameEvent.model_validate(state.current_event_data)
    assert (event.event_id, event.revision) == ("day:0", 2)
    if case == "missing_id":
        with pytest.raises(ValueError, match="stale_event_revision"):
            project_daily_choice(state, event, option_index=0)
    else:
        result = project_daily_choice(state, event, option_index=0).state
        assert (result.timeline["day_index"], result.mood) == (1, 51)
    assert (state.timeline["day_index"], state.mood) == (0, 50)


@pytest.mark.parametrize("field", ["decision_history", "story_history", "round_history"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["published", "missing", "withdrawn", "committed", "branch", "revision"])
async def test_only_the_published_replacement_can_recover_its_empty_menu(provider, field, stream, case):
    calls, _, _ = provider
    with receipts.game_session(False, revision=1) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        raw[field] = [dict(week=0, round=0, event_id="old", status="superseded", choice="返回")]
        published = migrate_legacy_state(raw)
        if case == "withdrawn":
            published[field][0]["event_id"] = "tower"
        if case == "committed":
            published[field].append(dict(week=0, round=0, choice="查看"))
        if case != "missing":
            store(game, published)
        damaged = deepcopy(published)
        damaged["current_event_data"]["options"] = []
        if case == "branch":
            damaged["save_branch"] = "b" * 32
        if case == "revision":
            damaged["current_event_data"]["revision"] += 1
        store(game, damaged)
        loop = reload_session().game_loop
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            response = await api.get(url + "/event") if stream else await api.post(url + "/event-sync")
            assert not calls
            if case != "published":
                assert response.status_code in (409, 503) or (stream and "event: error" in response.text)
                assert "event: complete" not in response.text and snapshots(game) == before
                return
            assert response.status_code == 200
            if stream:
                assert "event: complete" in response.text
            else:
                assert response.json() == published["current_event_data"]
            assert snapshots(game) == before + [published]
            result = await api.post(
                url + "/choice-sync", json={"event_id": "tower", "revision": 1, "option_index": 0},
                headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
            )
            loop._daily_postprocessor.shutdown(wait=True)
            assert result.status_code == 200
            after = snapshots(game)[-1]
            assert after["mood"] == published["mood"] + 1
            assert len(after["day_history"]) == 1 and after["day_history"][0]["event_id"] == "tower"
            assert not after[field] and after["replaced_weekly_records"][0]["record"] == raw[field][0]


async def test_replacement_publication_rechecks_mirrors_under_the_save_lock(provider, request):
    calls, _, _ = provider
    engine = request.getfixturevalue("db_engine")
    with receipts.game_session(False, revision=1) as (game, user, reload_session):
        published = migrate_legacy_state(snapshots(game)[-1])
        published["decision_history"] = [dict(week=0, round=0, event_id="old", status="superseded", choice="回家")]
        store(game, published)
        head = deepcopy(published)
        head["current_event_data"]["options"] = []
        store(game, head)
        loop = reload_session().game_loop
        before = snapshots(game)
        settled = deepcopy(head)
        commit_mirror(settled, "story_history")
        writes = []

        def settle_before_lock(conn, cursor, statement, *args):
            if not writes and statement.startswith("UPDATE games SET updated_at = updated_at"):
                writes.append(True)
                # A corrected mirror on the same head must also invalidate the proof.
                with SessionLocal.begin() as db:
                    latest = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                    latest.state_json = settled

        sql_event.listen(engine, "before_cursor_execute", settle_before_lock)
        try:
            async with client(user) as api:
                response = await api.post(f"/api/games/{game}/event-sync")
        finally:
            sql_event.remove(engine, "before_cursor_execute", settle_before_lock)
        assert writes == [True] and not calls
        assert response.status_code == 409 and snapshots(game) == before[:-1] + [settled]
        assert loop.current_event.options == []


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


@pytest.mark.parametrize("change", [
    "missing_load", "missing_marker", "history", "branch", "other_slot", "options", "timeline", "no_id",
    "no_revision", "pending_result",
])
def test_unproven_first_load_cannot_queue_recommended_projection(provider, change):
    calls, _, _ = provider
    with receipts.game_session(False, revision=1) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        if change in {"no_id", "no_revision"}:
            del raw["current_event_data"]["event_id" if change == "no_id" else "revision"]
            store(game, raw)
        loop = reload_session().game_loop
        if change == "missing_load":
            loop.player_state._loaded_weekly_slot = None
        elif change == "missing_marker":
            loop.player_state.scene_versions.clear()
        elif change == "history":
            raw["day_history"] = [{"day_index": 0, "choice": "出发"}]
        elif change == "branch":
            raw["save_branch"] = "f" * 32
        elif change == "other_slot":
            raw["current_round"] = 1
        elif change == "options":
            raw["current_event_data"]["options"].reverse()
        elif change == "timeline":
            raw["timeline_version"] = 2
        elif change == "pending_result":
            raw["resume_view"] = {"phase": "result"}
        store(game, raw)
        before = snapshots(game)
        set_feature("daily_recommended_prefetch", True)
        set_feature("daily_recommended_tts_prefetch", False)
        jobs = []
        assert ensure_daily_recommended_prefetch(
            game_id=game, user_id=user, game_loop=loop, submitter=jobs.append,
        ) is None
        assert not jobs and not calls and snapshots(game) == before


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("weekly,when", [
    (weekly, when) for weekly in (False, True)
    for when in ("loaded", "before_enqueue", "before_claim", "in_flight", "clean")
] + [(False, "later"), (True, "other_choice")])
async def test_prefetch_rechecks_weekly_settlement_against_storage(provider, field, when, weekly):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    calls, entered, release = provider
    set_feature("daily_recommended_tts_prefetch", False)
    with receipts.game_session(False, current=True, revision=1) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        if not weekly:
            raw = migrate_legacy_state(raw)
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
                if when == "other_choice":
                    assert entered.is_set()
                    async with client(user) as api:
                        result = await api.post(
                            f"/api/games/{game}/choice-sync",
                            json={"event_id": "tower", "revision": 1, "option_index": 1},
                            headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
                        )
                    assert result.status_code == 200
                # Only the text job runs. Never enqueue speculative media in this test.
                set_feature("daily_recommended_prefetch", False)
            finally:
                release.set()
            future.result(timeout=15)
        if when == "other_choice":
            loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)[-1]
            assert after["current_event_data"] is None and after["timeline"]["day_index"] == 1
            assert [r["choice_option_index"] for r in after["day_history"]] == [1]
            with SessionLocal() as db:
                row = db.get(DailyRecommendedPrefetch, task)
                assert row.status == "invalidated" and row.next_event_json is None
            return
        assert snapshots(game)[-1] == raw
        with SessionLocal() as db:
            row = db.get(DailyRecommendedPrefetch, task)
            if when in {"in_flight", "before_claim"}:
                assert row.status == "invalidated" and row.error_code == "source_mismatch"
                assert row.next_event_json is None
                assert bool(calls) == (when == "in_flight")
            else:
                assert calls and row.status == "story_ready" and row.next_event_json
                candidate = row.next_event_json
        if weekly and when == "clean":
            set_feature("daily_recommended_prefetch", True)
            async with client(user) as api:
                result = await api.post(
                    f"/api/games/{game}/choice-sync", json={"event_id": "tower", "revision": 1, "option_index": 0},
                    headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
                )
                loop._daily_postprocessor.shutdown(wait=True)
            assert result.status_code == 200
            saved = snapshots(game)[-1]
            assert saved["current_event_data"] == candidate and len(saved["day_history"]) == 1
            assert saved["day_history"][0]["choice_result"]["prefetch_hit"] is True
            with SessionLocal() as db:
                assert db.get(DailyRecommendedPrefetch, task).status == "consumed"
