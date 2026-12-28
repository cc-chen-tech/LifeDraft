"""Durable late-worker contracts using the production loader and SDK transport."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import create_engine

from src.api.routers.gameplay.sse_helpers import _persist_choice_state
from src.api.services.daily_worker_save import bind_daily_worker
from src.api.session_store import session_store
from src.database.models import Base
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.services.entity_recognition_service import clear_entity_recognition_cache
from tests.story_commit_fixture import GENERATION, ORIGINAL, PROSE, saved_story
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import (
    before_provider_reply,
    client,
    install_newer,
    snapshots,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]

REPLY = (
    '{"summary":"城楼有守军。","fact_updates":[],"items":[],"characters":[],"landmarks":[]}',
    "stop",
)


@pytest.fixture
def db_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'delayed-workers.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def pending():
    return {
        "event_id": "prior",
        "revision": 1,
        "day_index": 0,
        "story_date": "1421-04-10",
        "event_description": ORIGINAL,
        "choice": "登上城楼",
        "choice_option_index": 0,
        "postprocessing_status": "pending",
    }


@asynccontextmanager
async def loaded_story(way="saved", *, marker=None):
    clear_entity_recognition_cache()
    with saved_story(*([REPLY] * 3)) as (game_id, user, source, calls):
        if marker:
            source.player_state.resume_view = marker
            assert get_game_db().save_game_progress(game_id, source.player_state)
        assert session_store.remove(game_id, user)
        if way == "active":
            get_game_db().set_active_game(user, game_id)
        before = snapshots(game_id)
        async with client(user) as api:
            path = "active" if way == "active" else str(game_id)
            response = await api.get(f"/api/games/{path}")
        assert response.status_code == 200
        loop = session_store.get(game_id, user).game_loop
        try:
            loop.set_quality_level("expert", ai_generator=source.ai_generator)
            yield game_id, user, loop, calls, before
        finally:
            loop.shutdown()


@pytest.mark.parametrize("way", ["active", "saved", "choice"])
async def test_old_enrichment_callback_cannot_replace_a_newer_chapter(way):
    async with loaded_story(way) as (game_id, _user, loop, _calls, _):
        install_newer(game_id, loop)
        before = snapshots(game_id)
        saved = (
            _persist_choice_state(loop, game_id)
            if way == "choice"
            else loop._persist_daily_postprocess_state()
        )
        assert saved is False and snapshots(game_id) == before


@pytest.mark.parametrize("way", ["active", "saved"])
async def test_reopening_a_completed_result_is_read_only(way):
    async with loaded_story(way, marker={"phase": "result", "story_text": "已经抵达。"}) as (
        game_id,
        _user,
        loop,
        calls,
        before,
    ):
        assert loop.player_state.resume_view["phase"] == "result"
        assert snapshots(game_id) == before and not calls


async def test_loading_an_interrupted_worker_persists_only_the_recovery_marker():
    async with loaded_story(marker={"phase": "generating", "story_text": ""}) as (
        game_id,
        _user,
        loop,
        calls,
        before,
    ):
        assert loop.player_state.resume_view["phase"] == "failed"
        now = snapshots(game_id)
        assert len(now) == len(before) + 1 and not calls
        assert now[-1] == {**before[-1], "resume_view": loop.player_state.resume_view}


@pytest.mark.parametrize("branch", ["event", "choice", "body"])
async def test_old_record_with_the_same_id_cannot_apply_its_summary_after_change(branch):
    async with loaded_story() as (game_id, _user, loop, calls, _):
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)
        newer = []

        def supersede():
            changes = {
                "event": {"revision": 2},
                "choice": {"choice_option_index": 1},
                "body": {"event_description": "朝廷颁发了新政。"},
            }
            state.day_history = [{**pending(), **changes[branch]}]
            assert get_game_db().save_game_progress(game_id, state)
            newer.extend(snapshots(game_id))

        with before_provider_reply(loop, supersede):
            loop._process_daily_record("prior")
        assert calls and newer
        assert state.day_history[0]["postprocessing_status"] == "pending"
        assert snapshots(game_id) == newer


async def test_late_summary_can_merge_without_losing_an_independent_player_update():
    async with loaded_story() as (game_id, _user, loop, calls, _):
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)

        def add_fact():
            other = state.model_copy(deep=True)
            other.established_facts.append({"fact": "守军换防。"})
            other.mood += 1
            assert get_game_db().save_game_progress(game_id, other)

        starting_mood = state.mood
        with before_provider_reply(loop, add_fact):
            loop._process_daily_record("prior")
        latest = snapshots(game_id)[-1]
        assert calls and latest["day_history"][0]["postprocessing_status"] == "complete"
        assert latest["day_history"][0]["summary"] == "城楼有守军。"
        assert latest["mood"] == starting_mood + 1
        assert latest["established_facts"][-1]["fact"] == "守军换防。"
        assert state.established_facts == latest["established_facts"]


@pytest.mark.parametrize("field", ["revision", "choice_option_index", "options", "effects_applied"])
async def test_worker_cannot_overwrite_a_replaced_history_record_in_storage(field):
    async with loaded_story() as (game_id, _user, loop, calls, _):
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)
        newer = []

        def supersede_history():
            other = state.model_copy(deep=True)
            other.day_history[0][field] = {
                "revision": 8,
                "choice_option_index": 1,
                "options": [{"text": "登上城楼"}, {"text": "查看粮道"}],
                "effects_applied": {"energy": -1},
            }[field]
            assert get_game_db().save_game_progress(game_id, other)
            newer.extend(snapshots(game_id))

        with before_provider_reply(loop, supersede_history):
            loop._process_daily_record("prior")
        assert calls and newer
        assert snapshots(game_id) == newer


async def test_persisted_receipt_is_materialized_once_when_a_worker_finishes_after_an_edit():
    async with loaded_story() as (game_id, _user, loop, _calls, _):
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)
        state.day_history[0].update(
            postprocessing_status="complete",
            postprocessing={
                "narrative": {"summary": "城楼有守军。"},
                "world": {"commitment_updates": [{"action": "new", "description": "守城。"}]},
                "entities": {},
                "entities_materialized": {},
            },
        )
        state.four_week_summaries = [{"timeline_version": 2, "end_day": 0, "summary": "守城。"}]
        assert loop._persist_daily_postprocess_state()
        assert loop._persist_daily_postprocess_state()
        current = snapshots(game_id)[-1]
        assert len(current["world_model_data"]["active_commitments"]) == 1
        assert current["four_week_summaries"] == state.four_week_summaries
        assert len(current["four_week_summaries"]) == 1


@pytest.mark.parametrize(
    ("kind", "change"),
    [(kind, change) for kind in ("long_term", "yearly")
     for change in ("earlier", "effects", "terminal", "later")] + [("yearly", "period")],
)
async def test_summary_only_accepts_the_window_seen_by_the_model(kind, change):
    async with loaded_story() as (_id, _user, loop, calls, _):
        state = loop.player_state
        end = 27 if kind == "long_term" else 364
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=end + 1)
        state.day_history = [
            {**pending(), "effects_applied": {"mood": 1}},
            {
                **pending(), "event_id": "last", "day_index": end,
                "story_date": "1421-05-07" if end == 27 else "1422-04-09",
                "summary_milestones": [kind],
            },
        ]
        if change == "period":
            state.four_week_summaries = [
                {"timeline_version": 2, "start_day": 0, "end_day": 27, "summary": "粮道通畅。"},
            ]
        record = state.day_history[-1]

        def switch():
            if change == "earlier":
                state.day_history[0] = {**pending(), "event_description": "城门已经关闭。"}
            elif change == "effects":
                state.day_history[0]["effects_applied"]["mood"] = -1
            elif change == "terminal":
                record["choice"] = "离开城楼"
            elif change == "period":
                state.four_week_summaries[0]["summary"] = "粮道断绝。"
            else:
                state.day_history.append({**pending(), "event_id": "later", "day_index": end + 1})
                state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=end + 2)

        with before_provider_reply(loop, switch):
            loop._generate_daily_milestone_summaries(record, source_state=state)
        assert calls
        summary = state.yearly_summaries if kind == "yearly" else state.four_week_summaries
        assert bool(summary) is (change == "later")


async def test_worker_must_not_save_a_yearly_summary_of_an_older_stored_period():
    async with loaded_story() as (game_id, _user, loop, _calls, _):
        state = loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=365)
        state.day_history = [{**pending(), "day_index": 364, "summary_milestones": ["yearly"]}]
        period = {"timeline_version": 2, "start_day": 0, "end_day": 27, "summary": "守城。"}
        state.four_week_summaries = [period]
        updated = state.model_copy(deep=True)
        updated.four_week_summaries[0]["summary"] = "奔赴京师。"
        assert get_game_db().save_game_progress(game_id, updated)
        before = snapshots(game_id)
        state.day_history[0]["postprocessing_status"] = "complete"
        state.yearly_summaries = [
            {"timeline_version": 2, "start_day": 0, "end_day": 364, "summary": "守城满一年。"}
        ]
        assert not loop._persist_daily_postprocess_state()
        assert snapshots(game_id) == before


@pytest.mark.parametrize("mode", ["event", "event-sync"])
@pytest.mark.parametrize("result", ["failed", "complete"])
async def test_summary_during_next_generation_does_not_move_the_calendar(mode, result):
    """Real post-settlement timelines contain a derived False removed by deserialization."""
    from src.game.daily_timeline import advance_daily_timeline, build_daily_timeline

    with saved_story(*GENERATION, current=False) as (game_id, user, loop, calls):
        bind_daily_worker(loop, game_id)
        state = loop.player_state
        state.timeline = advance_daily_timeline({
            "timeline": build_daily_timeline(start_date="1421-04-10", day_index=0)
        })
        state.day_history = [pending()]
        assert state.timeline.get("game_over") is False
        assert get_game_db().save_game_progress(game_id, state)
        receipts = []

        def finish_yesterday():
            record = state.day_history[0]
            if result == "complete":
                record["postprocessing"] = {
                    "narrative": {"summary": "城楼有守军。"},
                    "world": {}, "entities": {}, "entities_materialized": {},
                }
            else:
                record["postprocessing_error"] = "extraction failed"
            record["postprocessing_status"] = result
            receipts.append(loop._persist_daily_postprocess_state())

        url = f"/api/games/{game_id}/{mode}"
        async with client(user) as api:
            with before_provider_reply(loop, finish_yesterday):
                response = await (api.get(url) if mode == "event" else api.post(url))
            assert receipts == [True]
            assert response.status_code == 200
            if mode == "event":
                assert "event: complete" in response.text and "event: error" not in response.text
            latest = snapshots(game_id)[-1]
            assert latest["current_event_data"]["event_description"] == PROSE
            assert latest["day_history"][0]["postprocessing_status"] == result
            assert latest["timeline"]["day_index"] == 1
            assert (await api.post(f"/api/games/{game_id}/event-sync")).json() == latest["current_event_data"]
            assert len(calls) == 3


@pytest.mark.parametrize("start,day", [("1421-04-10", 2), ("1421-04-11", 1)])
async def test_worker_still_rejects_a_real_calendar_change(start, day):
    from src.game.daily_timeline import build_daily_timeline

    async with loaded_story() as (game_id, _user, loop, _calls, _):
        advanced = loop.player_state.model_copy(deep=True)
        advanced.timeline = build_daily_timeline(start_date=start, day_index=day)
        assert get_game_db().save_game_progress(game_id, advanced)
        before = snapshots(game_id)
        assert not loop._persist_daily_postprocess_state()
        assert snapshots(game_id) == before


async def test_summary_cannot_write_untrusted_derived_dates_back_to_storage():
    async with loaded_story() as (game_id, _user, loop, _calls, _):
        before = snapshots(game_id)[-1]["timeline"]
        loop.player_state.timeline["current_date"] = "1999-12-31"
        assert loop._persist_daily_postprocess_state()
        assert snapshots(game_id)[-1]["timeline"]["current_date"] == before["current_date"]


@pytest.mark.parametrize("mode", ["event", "event-sync"])
async def test_next_generation_failure_keeps_an_independent_summary(mode):
    """A new provider failure cannot restore yesterday's already completed receipt."""
    import httpx

    rejected = httpx.Response(400, json={"error": {"message": "rejected", "code": "invalid"}})
    with saved_story(*([rejected] * 12), current=False) as (game_id, user, loop, calls):
        bind_daily_worker(loop, game_id)
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)
        wrote = []

        def finish_yesterday():
            state.day_history[0].update(
                postprocessing_status="complete",
                postprocessing={
                    "narrative": {"summary": "关内已换防。"},
                    "world": {}, "entities": {}, "entities_materialized": {},
                },
            )
            wrote.append(loop._persist_daily_postprocess_state())

        url = f"/api/games/{game_id}/{mode}"
        async with client(user) as api:
            with before_provider_reply(loop, finish_yesterday):
                response = await (api.get(url) if mode == "event" else api.post(url))
            assert calls and wrote == [True]
            if mode == "event":
                assert "event: error" in response.text and "event: complete" not in response.text
            else:
                assert response.status_code >= 400
        latest = snapshots(game_id)[-1]
        assert latest["resume_view"]["phase"] == "failed"
        assert not latest.get("current_event_data")
        assert latest["day_history"][0]["postprocessing_status"] == "complete"
        assert state.day_history == latest["day_history"]
        assert latest["day_history"][0]["summary"] == "关内已换防。"


async def test_repair_of_completed_milestone_replaces_only_its_invalid_database_row():
    async with loaded_story() as (game_id, _user, loop, calls, _):
        state = loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=28)
        state.day_history = [{**pending(), "day_index": 27, "summary_milestones": ["long_term"],
                              "postprocessing_status": "complete"}]
        state.four_week_summaries = [
            {"timeline_version": 2, "start_day": 0, "end_day": 27, "summary": "这4周平静地度过了。"}
        ]
        assert get_game_db().save_game_progress(game_id, state)
        loop._process_daily_record("prior")
        loop._process_daily_record("prior")
        assert len(calls) == 1
        current = snapshots(game_id)[-1]
        (period,) = current["four_week_summaries"]
        assert "守军" in period["summary"]
        assert "postprocessing" not in current["day_history"][0]
        assert current["day_history"][0]["postprocessing_status"] == "complete"


async def test_period_save_cannot_erase_a_new_daily_receipt_at_lock_handoff():
    from threading import Event, current_thread

    with saved_story(*([REPLY] * 4)) as (game_id, _user, loop, _):
        state = loop.player_state
        state.day_history = [pending()]
        assert get_game_db().save_game_progress(game_id, state)
        bind_daily_worker(loop, game_id)
        lock = loop._daily_mutation_lock
        handoff, persisted = Event(), Event()

        class Handoff:
            def __enter__(self):
                lock.acquire()

            def __exit__(self, *args):
                ready = (
                    current_thread().name.startswith("daily-postproc")
                    and "postprocessing" in state.day_history[0] and not handoff.is_set()
                )
                lock.release()
                if ready:
                    handoff.set()
                    assert persisted.wait(5)

        loop._daily_mutation_lock = Handoff()

        def period_save():
            try:
                assert handoff.wait(5)
                assert loop._persist_daily_postprocess_state()
            finally:
                persisted.set()

        period = loop._period_postprocessor.submit(period_save)
        day = loop._daily_postprocessor.submit(loop._process_daily_record, "prior")
        day.result(timeout=10)
        period.result(timeout=10)
        for row in (state.day_history[0], snapshots(game_id)[-1]["day_history"][0]):
            assert row["postprocessing_status"] == "complete"
            assert row.get("summary") == "城楼有守军。"
            assert "entities_materialized" in row["postprocessing"]


@pytest.mark.parametrize("status", ["failed", "complete"])
async def test_competing_milestone_worker_cannot_downgrade_a_day_or_block_the_next(status):
    with saved_story() as (game_id, _user, loop, _):
        state = loop.player_state
        state.day_history = [
            {**pending(), "day_index": 27, "summary_milestones": ["long_term"],
             "postprocessing_status": "complete", "summary": "最先写入的摘要。"},
            {**pending(), "day_index": 28, "event_id": "next"},
        ]
        if status == "complete":
            state.day_history[0]["postprocessing"] = {"narrative": {"summary": "最先写入的摘要。"}}
        assert get_game_db().save_game_progress(game_id, state)
        bind_daily_worker(loop, game_id)
        state.day_history[0]["postprocessing_status"] = status
        if status == "complete":
            state.day_history[0]["postprocessing"] = {"narrative": {"summary": "迟到的摘要。"}}
        state.day_history[1].update(
            postprocessing_status="complete",
            postprocessing={"entities_materialized": {}, "world": {}, "entities": {},
                            "narrative": {"summary": "隔日开城。"}},
        )
        assert loop._persist_daily_postprocess_state()
        first, second = snapshots(game_id)[-1]["day_history"]
        assert first["postprocessing_status"] == "complete"
        assert first["summary"] == "最先写入的摘要。"
        assert second["postprocessing_status"] == "complete" and second["summary"] == "隔日开城。"


@pytest.mark.parametrize("action", ["retire", "replace", "shutdown"])
async def test_retired_period_worker_stops_before_another_segment(action):
    with saved_story(*([REPLY] * 5)) as (game_id, user, loop, calls):
        state = loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=28)
        state.day_history = [
            {**pending(), "day_index": i, "event_id": f"settled-{i}", "postprocessing_status": "complete",
             "event_description": "门楼传来一阵响动。" * 200}
            for i in range(28)
        ]
        last = state.day_history[-1]
        last["summary_milestones"] = ["long_term"]
        assert get_game_db().save_game_progress(game_id, state)
        bind_daily_worker(loop, game_id)

        def retire():
            if action == "replace":
                from src.game.game_loop import GameLoop

                replacement = GameLoop(ai_generator=loop.ai_generator)
                session_store.put(game_id, replacement, user_id=user)
                replacement.shutdown()
            elif action == "shutdown":
                loop.shutdown()
            else:
                assert session_store.remove(game_id, user)

        with before_provider_reply(loop, retire):
            loop._process_daily_record(last["event_id"])
        assert len(calls) == 1
        assert not state.four_week_summaries and not snapshots(game_id)[-1]["four_week_summaries"]
