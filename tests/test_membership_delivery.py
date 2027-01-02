"""Meter only playable saved chapters, independent of transport or speculative work."""

import pytest

from src.database.models import SessionLocal, User
from src.services import daily_recommended_prefetch as prefetch
from src.services.membership import (QuotaExhausted, consume_chapter, issue,
                                     redeem, status)
from tests import test_daily_chapter_prefetch as chapters
from tests import test_story_sleep_mode as sleep
from tests.story_commit_fixture import (GENERATION,  # noqa: F401
                                        isolated_story_settings, refuse_write,
                                        saved_story)
from tests.story_snapshot_fixture import (before_provider_reply,  # noqa: F401
                                          client, db_engine, snapshots)

pytestmark = pytest.mark.integration
game = chapters.game
reader_session = sleep.reader_session
reader = sleep.reader


def _enroll(uid, *, spent=0, paid=False):
    with SessionLocal.begin() as db:
        owner = db.get(User, uid)
        owner.public_id = "READER01"
        db.flush()
        offer = ("starter", 990, "pay-0123456789") if paid else ("trial", 0, None)
        redeem(db, uid, issue(db, owner.public_id, *offer))
        for n in range(spent):
            consume_chapter(db, uid, 300, f"slot-{n}")


def _remaining(uid):
    with SessionLocal() as db:
        return status(db, uid).remaining


@pytest.mark.usefixtures("isolated_story_settings")
class TestGeneratedChapters:
    @pytest.mark.parametrize(
        "route", ["choice", "choice-sync", "custom-choice", "custom-choice-sync"]
    )
    @pytest.mark.parametrize("rounds", [1, 3])
    async def test_weekly_last_choice_needs_no_extra_chapter(self, route, rounds):
        from config.settings import settings
        from src.database.singletons import get_game_db
        from tests.test_weekly_choice_authority import choice, result, weekly

        with weekly(route) as (game_id, uid, loop, calls):
            _enroll(uid, spent=3)
            state = loop.player_state
            state.rounds_per_week = rounds
            state.week = settings.TOTAL_WEEKS - 1
            state.current_round = rounds - 1
            assert get_game_db().save_game_progress(game_id, state)
            async with client(uid) as api:
                action = {**choice(route), "event_id": "tower", "revision": 1}
                reply = await api.post(f"/api/games/{game_id}/{route}", json=action)
                assert result(reply, route)["game_over"] is True
            assert snapshots(game_id)[-1]["resume_view"]["phase"] == "ending"
            assert calls and _remaining(uid) == 0

    @pytest.mark.parametrize("weeks_left, round_index", [(1, 1), (2, 2)])
    async def test_weekly_nonterminal_choice_still_checks_credit(self, weeks_left, round_index):
        from config.settings import settings
        from src.database.singletons import get_game_db
        from tests.test_weekly_choice_authority import NORMAL, weekly

        with weekly("choice-sync") as (game_id, uid, loop, calls):
            _enroll(uid, spent=3)
            state = loop.player_state
            state.week = settings.TOTAL_WEEKS - weeks_left
            state.rounds_per_week = 3
            state.current_round = round_index
            assert get_game_db().save_game_progress(game_id, state)
            async with client(uid) as api:
                reply = await api.post(f"/api/games/{game_id}/choice-sync", json=NORMAL)
                assert reply.status_code == 402 and not calls

    @pytest.mark.parametrize("daily", [True, False])
    async def test_real_generation_and_saved_session_replay_cost_one_chapter(self, daily):
        with saved_story(*GENERATION, daily=daily, current=False) as (game_id, uid, loop, calls):
            _enroll(uid, spent=2)
            url = f"/api/games/{game_id}"
            async with client(uid) as api:
                first = await api.post(f"{url}/event-sync")
                assert first.status_code == 200, first.text
                assert _remaining(uid) == 0
                assert (
                    first.json()["event_id"]
                    == snapshots(game_id)[-1]["current_event_data"]["event_id"]
                )
                count = len(calls)
                replay = await api.get(f"{url}/event", headers={"Last-Event-ID": "0"})
                assert "event: complete" in replay.text and len(calls) == count > 0
                assert _remaining(uid) == 0

    async def test_out_of_quota_stops_both_routes_before_provider_and_progress(self):
        with saved_story(*GENERATION, current=False) as (game_id, uid, loop, calls):
            _enroll(uid, spent=3)
            initial = snapshots(game_id)
            url = f"/api/games/{game_id}"
            async with client(uid) as api:
                for result in [await api.post(f"{url}/event-sync"), await api.get(f"{url}/event")]:
                    assert result.status_code == 402
                    assert result.json()["detail"]["code"] == "CHAPTER_QUOTA_EXHAUSTED"
            assert not calls and snapshots(game_id) == initial

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_another_game_spends_last_chapter_during_generation(self, streaming):
        with saved_story(*GENERATION, *GENERATION, current=False) as (game_id, uid, loop, calls):
            _enroll(uid, spent=2)

            def spend_elsewhere():
                with SessionLocal.begin() as db:
                    consume_chapter(db, uid, 999, "another-game")

            url = f"/api/games/{game_id}"
            async with client(uid) as api:
                with before_provider_reply(loop, spend_elsewhere):
                    if streaming:
                        result = await api.get(f"{url}/event")
                        assert "event: error" in result.text and "event: story" not in result.text
                    else:
                        result = await api.post(f"{url}/event-sync")
                        assert result.status_code == 402
                    assert "CHAPTER_QUOTA_EXHAUSTED" in result.text
                assert calls and loop.current_event is None and _remaining(uid) == 0
                assert snapshots(game_id)[-1]["resume_view"]["phase"] == "failed"
                with SessionLocal.begin() as db:
                    redeem(db, uid, issue(db, "READER01", "starter", 990, "pay-12345678"))
                result = await api.post(f"{url}/event-sync")
                assert result.status_code == 200 and _remaining(uid) == 9

    @pytest.mark.parametrize("daily", [True, False])
    @pytest.mark.parametrize("stream", [True, False])
    @pytest.mark.parametrize("spent", [0, 3])
    async def test_replacing_pre_enrollment_prose_with_missing_options_is_free(
        self, daily, stream, spent, monkeypatch
    ):
        from src.database.singletons import get_game_db

        monkeypatch.setenv("ENABLE_PROTECT_NARRATIVE_CANDIDATES", "true")
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true" if daily else "false")
        with saved_story(*GENERATION, daily=daily) as (game_id, uid, loop, calls):
            state = loop.player_state
            state.current_event_data = dict(state.current_event_data, options=[])
            db = get_game_db()
            assert db.save_game_progress(game_id, state)
            loop.load_game(db.load_saved_game(game_id, uid), resume_workers=False)
            assert loop.current_event and not loop.current_event.options
            _enroll(uid, spent=spent)
            url = f"/api/games/{game_id}/regenerate"
            async with client(uid) as api:
                if stream:
                    assert "event: complete" in (await api.get(f"{url}-stream")).text
                else:
                    assert (await api.post(url, json={"language": "zh"})).status_code == 200
            saved = snapshots(game_id)[-1]["current_event_data"]
            assert calls and saved["event_id"] == "tower" and saved["revision"] == 2
            assert saved["options"] and _remaining(uid) == 3 - spent

    @pytest.mark.parametrize("daily", [True, False])
    @pytest.mark.parametrize("spent", [0, 3])
    async def test_regenerate_without_a_saved_chapter_requires_one_credit(self, daily, spent):
        with saved_story(*GENERATION, daily=daily, current=False) as (game_id, uid, loop, calls):
            _enroll(uid, spent=spent)
            url = f"/api/games/{game_id}/regenerate"
            async with client(uid) as api:
                result = await api.post(url, json={"language": "zh"})
            if spent == 3:
                assert result.status_code == 402 and not calls and _remaining(uid) == 0
            else:
                assert result.status_code == 200 and calls
                assert snapshots(game_id)[-1]["current_event_data"]["options"]
                assert _remaining(uid) == 2

    async def test_replacing_existing_text_and_recovering_the_reply_do_not_double_charge(self):
        with saved_story(*GENERATION, current=True) as (game_id, uid, loop, calls):
            _enroll(uid)
            url = f"/api/games/{game_id}/regenerate-stream"
            async with client(uid) as api:
                assert "event: complete" in (await api.get(url)).text
                assert (
                    "event: complete" in (await api.get(url, headers={"Last-Event-ID": "0"})).text
                )
            assert calls and loop.current_event.revision == 2 and _remaining(uid) == 3


class TestRecommendedChapters:
    @pytest.fixture(autouse=True)
    def _switches(self):
        from config.feature_flags import reset_features, set_feature

        set_feature("daily_timeline_v2", True)
        set_feature("daily_recommended_prefetch", True)
        set_feature("daily_recommended_tts_prefetch", False)
        set_feature("daily_world_projection_v1", False)
        set_feature("daily_choice_payoff", False)
        try:
            yield
        finally:
            reset_features()

    @pytest.mark.parametrize("route", ["choice", "choice-sync"])
    def test_sleep_and_repeated_choice_consume_only_the_promoted_chapter(
        self,
        reader,
        reader_session,
        game,
        route,
        monkeypatch,
    ):
        monkeypatch.delenv(sleep.GRANT)
        uid = reader_session.user_id
        _enroll(uid, paid=True, spent=9)
        chapters._ready(*chapters._claim(game))
        source = sleep.story_source_digest(game.current_event, game.player_state.save_branch)
        assert _remaining(uid) == 1
        result = sleep._submit(reader, game, route)
        assert result.status_code == 200 and "event: error" not in result.text
        assert chapters._saved(game)["current_event_data"]["event_id"] == "day-1-event"
        assert _remaining(uid) == 0
        replay = reader.post(
            f"/{game.game_id}/{route}",
            headers={"X-Story-Source-Branch": "original", "X-Story-Source-SHA256": source},
            json={"event_id": "day-0-event", "revision": 1, "option_index": 1, "sleep_mode": True},
        )
        assert replay.status_code != 402
        assert len(chapters._saved(game)["day_history"]) == 1 and _remaining(uid) == 0

    def test_late_worker_only_spends_when_its_chapter_is_published(self, reader_session, game):
        uid = reader_session.user_id
        _enroll(uid)
        task_id, token = chapters._claim(game)
        assert not chapters._choose(game, session=reader_session)["prefetch_hit"]
        chapters._ready(task_id, token)
        assert _remaining(uid) == 3
        assert prefetch.probe_demanded_prefetch(game_id=game.game_id, game_loop=game).event
        assert _remaining(uid) == 2

    def test_rejected_save_rolls_back_charge_and_prefetch_together(self, reader_session, game):
        uid = reader_session.user_id
        _enroll(uid)
        chapters._ready(*chapters._claim(game))
        with refuse_write(game.game_id), pytest.raises(
            RuntimeError, match="daily_choice_persistence_failed"
        ):
            chapters._choose(game, session=reader_session)
        assert _remaining(uid) == 3 and not chapters._saved(game)["day_history"]
        assert chapters._choose(game, session=reader_session)["prefetch_hit"]
        assert _remaining(uid) == 2

    @pytest.mark.parametrize("route", ["choice", "choice-sync"])
    def test_zero_balance_only_allows_the_last_daily_choice(
        self, reader, reader_session, game, route
    ):
        from config.settings import settings
        from src.database.singletons import get_game_db
        from src.game.daily_timeline import (DAILY_TIMELINE_TOTAL_DAYS,
                                             build_daily_timeline)

        uid = reader_session.user_id
        _enroll(uid, spent=3)
        state = game.player_state
        # A migrated story's old round counters do not determine its ending.
        state.week = settings.TOTAL_WEEKS - 1
        state.current_round = state.rounds_per_week - 1
        for remaining in (2, 1):
            state.timeline = build_daily_timeline(
                start_date="2026-08-13", day_index=DAILY_TIMELINE_TOTAL_DAYS - remaining
            )
            game.current_event.story_date = state.timeline["current_date"]
            state.current_event_data = game.current_event.model_dump()
            assert get_game_db().save_game_progress(game.game_id, state)
            result = sleep._submit(reader, game, route, sleep=False)
            if remaining == 2:
                assert result.status_code == 402 and not chapters._saved(game)["day_history"]
            else:
                assert result.status_code == 200 and "event: error" not in result.text
                assert chapters._saved(game)["timeline"]["game_over"]
                assert _remaining(uid) == 0

    @pytest.mark.parametrize("route", ["choice", "choice-sync"])
    def test_zero_balance_keeps_current_menu_and_never_starts_speculation(
        self,
        reader,
        reader_session,
        game,
        route,
    ):
        uid = reader_session.user_id
        _enroll(uid, spent=3)
        pending = []
        task = prefetch.ensure_daily_recommended_prefetch(
            game_id=game.game_id,
            game_loop=game,
            user_id=uid,
            submitter=pending.append,
        )
        assert task is None and not pending
        denied = sleep._submit(reader, game, route, sleep=False)
        assert (
            denied.status_code == 402
            and denied.json()["detail"]["code"] == "CHAPTER_QUOTA_EXHAUSTED"
        )
        with pytest.raises(QuotaExhausted):
            chapters._choose(game, session=reader_session)
        assert (
            not chapters._saved(game)["day_history"]
            and game.current_event.event_id == "day-0-event"
        )
