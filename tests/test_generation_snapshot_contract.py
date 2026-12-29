"""Generation, replay and refusal through bound sessions and a real snapshot database."""

import json

import httpx
import pytest
from sqlalchemy import event

from src.api.routers.gameplay.sse_helpers import _set_generation_resume_view, stream_regenerate
from src.api.session_store import session_store
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from tests.story_commit_fixture import (
    GENERATION,
    ORIGINAL,
    PROSE,
    OPTIONS_REPLY,
    saved_story,
)
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.story_snapshot_fixture import before_provider_reply, client, install_newer, snapshots

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("cursor", ["0", "-1"])
async def test_reconnecting_only_replays_the_saved_replacement(daily, cursor):
    with saved_story(*GENERATION, *GENERATION, daily=daily) as (game_id, user, loop, calls):
        async with client(user) as api:
            url = f"/api/games/{game_id}/regenerate-stream"
            first = await api.get(url)
            assert first.status_code == 200 and "event: complete" in first.text
            initial = snapshots(game_id)
            assert initial[-1]["current_event_data"]["event_description"] == PROSE
            replay = await api.get(url, headers={"Last-Event-ID": cursor})
        assert len(calls) == 3
        assert replay.status_code == 200
        assert snapshots(game_id) == initial
        assert replay.text.count("event: complete") == 1
        complete = json.loads(replay.text.split("event: complete\ndata: ")[1].splitlines()[0])
        assert complete == initial[-1]["current_event_data"] == loop.current_event.model_dump()
        assert (complete["event_id"], complete["revision"]) == ("tower", 2)
        if cursor == "0":
            assert "event: story" not in replay.text


@pytest.mark.parametrize("cursor", ["0", "-1"])
async def test_reconnect_after_a_newer_edit_does_not_replay_or_regenerate(cursor):
    revised = PROSE.replace("木窗", "木门")
    with saved_story(*GENERATION, (revised, "stop"), OPTIONS_REPLY, *GENERATION) as (
        game_id,
        user,
        loop,
        calls,
    ):
        async with client(user) as api:
            url = f"/api/games/{game_id}"
            response = await api.get(f"{url}/regenerate-stream")
            assert "event: complete" in response.text and loop.current_event.revision == 2
            edit = await api.post(
                f"{url}/rewrite",
                json={
                    "full_story": PROSE,
                    "segment_to_replace": "木窗",
                    "user_instruction": "换成木门",
                    "event_id": "tower",
                    "revision": 2,
                },
            )
            assert edit.status_code == 200 and loop.current_event.revision == 3
            before = snapshots(game_id)
            replay = await api.get(f"{url}/regenerate-stream", headers={"Last-Event-ID": cursor})
        assert "event: error" in replay.text
        assert "event: complete" not in replay.text and "event: story" not in replay.text
        assert "木窗" not in replay.text
        assert snapshots(game_id) == before
        assert len(calls) == 5


@pytest.mark.parametrize("daily", [True, False])
async def test_reconnect_checks_the_saved_version_even_when_the_live_loop_is_stale(daily):
    with saved_story(*GENERATION, *GENERATION, daily=daily) as (game_id, user, loop, calls):
        async with client(user) as api:
            url = f"/api/games/{game_id}/regenerate-stream"
            assert "event: complete" in (await api.get(url)).text
            install_newer(game_id, loop)
            before = snapshots(game_id)
            replay = await api.get(url, headers={"Last-Event-ID": "-1"})
        assert "event: error" in replay.text
        assert "event: story" not in replay.text and "event: complete" not in replay.text
        assert len(calls) == 3
        assert snapshots(game_id) == before


@pytest.mark.parametrize("route", ["regenerate", "regenerate-stream", "event"])
@pytest.mark.parametrize("daily", [True, False])
async def test_stale_session_never_spends_or_saves_even_a_resume_marker(daily, route):
    with saved_story(*GENERATION, daily=daily, current=route != "event") as (
        game_id,
        user,
        loop,
        calls,
    ):
        install_newer(game_id, loop)
        before = snapshots(game_id)
        async with client(user) as api:
            url = f"/api/games/{game_id}/{route}"
            response = (
                await api.post(url, json={"language": "zh"})
                if route == "regenerate"
                else await api.get(url)
            )
        assert calls == []
        assert snapshots(game_id) == before
        if route == "regenerate":
            assert response.status_code == 409
        else:
            assert "event: error" in response.text and "event: complete" not in response.text


@pytest.mark.parametrize("phase", ["generating", "failed", "options"])
def test_detached_resume_update_cannot_overwrite_a_new_event(phase):
    with saved_story() as (game_id, _, loop, _calls):
        install_newer(game_id, loop)
        before = snapshots(game_id)
        assert not _set_generation_resume_view(loop, game_id, phase)
        assert snapshots(game_id) == before
        assert loop.player_state.resume_view is None


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("route", ["regenerate", "regenerate-stream", "event"])
async def test_other_session_wins_between_model_dispatch_and_commit(daily, route):
    with saved_story(*GENERATION, daily=daily, current=route != "event") as (
        game_id,
        user,
        loop,
        calls,
    ):
        first = loop.current_event
        newer = []

        def interleave():
            newer.append(install_newer(game_id, loop))

        with before_provider_reply(loop, interleave):
            async with client(user) as api:
                url = f"/api/games/{game_id}/{route}"
                result = (
                    await api.post(url, json={"language": "zh"})
                    if route == "regenerate"
                    else await api.get(url)
                )
        assert calls and len(newer) == 1
        saved = snapshots(game_id)
        assert saved[-1]["current_event_data"] == newer[0]
        assert saved[-1]["resume_view"] is None
        assert saved[-1]["established_facts"][-1]["fact"] == "另一会话已经核验道路。"
        assert "event: complete" not in result.text and "event: story" not in result.text
        assert loop.current_event == first
        if route == "regenerate":
            assert result.status_code == 409
        else:
            assert "event: error" in result.text


@pytest.mark.parametrize("daily", [True, False])
async def test_live_chapter_stays_readable_while_replacement_save_is_unconfirmed(daily):
    with saved_story(*GENERATION, daily=daily) as (game_id, user, loop, calls):
        observations = []
        original = loop.current_event.model_dump()
        engine = SessionLocal.kw["bind"]

        def observe(_conn, _cursor, sql, _parameters, _context, _many):
            if sql.startswith("INSERT INTO game_states"):
                visible = loop.current_event.model_dump() if loop.current_event else None
                observations.append((visible, loop.player_state.current_event_data))

        event.listen(engine, "before_cursor_execute", observe)
        try:
            async with client(user) as api:
                result = await api.get(f"/api/games/{game_id}/regenerate-stream")
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert len(calls) == 3 and "event: complete" in result.text
        assert observations and all(a == b == original for a, b in observations)
        assert loop.current_event.event_description == PROSE


@pytest.mark.parametrize("daily", [True, False])
async def test_subscriber_revalidates_after_it_was_paused_before_delivery(daily):
    with saved_story(*GENERATION, daily=daily) as (game_id, user, loop, calls):
        session = session_store.get(game_id, user)
        stream = stream_regenerate(loop, game_id, session=session)
        async for frame in stream:
            if "event: story" in frame:
                break
        else:
            pytest.fail("No story received")
        install_newer(game_id, loop)
        rest = "".join([frame async for frame in stream])
        assert "event: error" in rest and "event: complete" not in rest
        assert len(calls) == 3


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("route", ["event", "event-sync"])
async def test_already_saved_fast_path_refuses_an_outdated_live_event(daily, route):
    with saved_story(daily=daily) as (game_id, user, loop, calls):
        install_newer(game_id, loop)
        async with client(user) as api:
            url = f"/api/games/{game_id}/{route}"
            result = (
                await api.get(url, headers={"Last-Event-ID": "-1"})
                if route == "event"
                else await api.post(url, json={})
            )
        assert result.status_code == 409 or "event: error" in result.text
        assert "event: complete" not in result.text and "登上城楼" not in result.text
        assert not calls


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("cursor", ["-1", "0"])
async def test_reconnect_without_an_operation_does_not_invent_a_replacement(daily, cursor):
    with saved_story(*GENERATION, daily=daily) as (game_id, user, _loop, calls):
        async with client(user) as api:
            url = f"/api/games/{game_id}/regenerate-stream"
            replay = await api.get(url, headers={"Last-Event-ID": cursor})
            assert "event: error" in replay.text and "event: complete" not in replay.text
            error = json.loads(replay.text.split("event: error\ndata: ")[1].splitlines()[0])
            assert error["code"] == "STALE_EVENT_REVISION"
            assert (await api.get(url, headers={"Last-Event-ID": "broken"})).status_code == 400
        assert not calls and len(snapshots(game_id)) == 1


@pytest.mark.parametrize("daily", [True, False])
async def test_enrichment_committed_by_another_session_survives_the_new_story(daily):
    with saved_story(*GENERATION, daily=daily) as (game_id, user, loop, calls):

        def add_fact():
            enriched = loop.player_state.model_copy(deep=True)
            enriched.established_facts.append({"fact": "粮道已经疏通。"})
            assert get_game_db().save_game_progress(game_id, enriched)

        with before_provider_reply(loop, add_fact):
            async with client(user) as api:
                result = await api.get(f"/api/games/{game_id}/regenerate-stream")
        saved = snapshots(game_id)[-1]
        assert len(calls) == 3 and "event: complete" in result.text
        assert saved["current_event_data"]["event_description"] == PROSE
        assert saved["established_facts"] == loop.player_state.established_facts
        assert saved["established_facts"][-1]["fact"] == "粮道已经疏通。"


@pytest.mark.parametrize("daily", [True, False])
async def test_sync_subscriber_and_sse_reconnect_follow_the_same_running_job(daily):
    import asyncio
    from threading import Event

    with saved_story(*GENERATION, *GENERATION, daily=daily) as (game_id, user, loop, calls):
        started = Event()
        finish = Event()

        def hold():
            started.set()
            assert finish.wait(timeout=10)

        with before_provider_reply(loop, hold):
            async with client(user) as api:
                url = f"/api/games/{game_id}/regenerate"
                pending = asyncio.create_task(api.post(url, json={"language": "zh"}))
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    session = session_store.get(game_id, user)
                    stream = stream_regenerate(loop, game_id, session, last_event_id=-1)
                    initial = await anext(stream)
                    assert (
                        "resuming" in initial and loop.current_event.event_description == ORIGINAL
                    )
                finally:
                    finish.set()
                response = await pending
                completion = "".join([part async for part in stream])
            assert response.status_code == 200 and "event: complete" in completion
        assert len(calls) == 3
        assert loop.current_event.model_dump() == response.json()["event"]
        assert snapshots(game_id)[-1]["current_event_data"] == response.json()["event"]


@pytest.mark.parametrize("daily", [True, False])
async def test_stale_generation_after_session_replacement_cannot_write_a_failure_marker(daily):
    from src.game.game_loop import GameLoop

    with saved_story(*GENERATION, daily=daily) as (game_id, user, loop, calls):
        other = GameLoop(language="zh", ai_generator=loop.ai_generator, quality_level="expert")
        other.load_game(get_game_db().load_saved_game(game_id, user))
        before = snapshots(game_id)
        try:

            def replace():
                session_store.put(game_id, other, user_id=user)

            with before_provider_reply(loop, replace):
                async with client(user) as api:
                    result = await api.get(f"/api/games/{game_id}/regenerate-stream")
            assert "event: error" in result.text and "event: complete" not in result.text
            assert calls and snapshots(game_id) == before
            assert other.current_event.event_description == ORIGINAL
        finally:
            other.shutdown()


@pytest.mark.parametrize("daily", [True, False])
async def test_failed_replacement_keeps_a_playable_chapter_through_reconnect(daily):
    rejected = httpx.Response(400, json={"error": {"message": "rejected", "code": "invalid"}})
    with saved_story(*([rejected] * 12), daily=daily) as (game_id, user, loop, calls):
        initial = snapshots(game_id)
        session = session_store.get(game_id, user)
        session.cache_sse_chunk(ORIGINAL)
        session.set_cached_options(1, 1, [{"text": "旧选项"}], ORIGINAL)
        async with client(user) as api:
            url = f"/api/games/{game_id}/regenerate-stream"
            result = await api.get(url)
            count = len(calls)
            replay = await api.get(url, headers={"Last-Event-ID": "-1"})
        assert len(calls) == count > 0
        assert "event: error" in result.text and "event: error" in replay.text
        assert loop.current_event.event_description == ORIGINAL
        assert snapshots(game_id) == initial
        assert session.sse_cache == [ORIGINAL]
        assert session.get_cached_options(1, 1, ORIGINAL) == [{"text": "旧选项"}]


@pytest.mark.parametrize("daily", [True, False])
async def test_acknowledgement_on_a_stale_session_cannot_restore_an_old_save(daily):
    with saved_story(daily=daily) as (game_id, user, loop, calls):
        loop.player_state.resume_view = {"phase": "result", "story_text": ORIGINAL}
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        install_newer(game_id, loop)
        initial = snapshots(game_id)
        async with client(user) as api:
            result = await api.post(f"/api/games/{game_id}/resume-view/acknowledge")
        assert result.status_code == 409 and snapshots(game_id) == initial
        assert loop.player_state.resume_view["phase"] == "result"
        assert not calls


@pytest.mark.parametrize("daily", [True, False])
async def test_live_event_inconsistent_with_saved_state_cannot_leak_or_start_work(daily):
    with saved_story(*GENERATION, daily=daily) as (game_id, user, loop, calls):
        loop.current_event = loop.current_event.model_copy(update={"event_description": "临时稿。"})
        initial = snapshots(game_id)
        async with client(user) as api:
            for path in ("event", "regenerate-stream"):
                result = await api.get(f"/api/games/{game_id}/{path}")
                assert result.status_code == 409 or "event: error" in result.text
                assert "临时稿" not in result.text
        assert not calls and snapshots(game_id) == initial


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("replace", [True, False])
async def test_removed_session_cannot_commit_a_late_result_or_failure_marker(daily, replace):
    rejected = httpx.Response(400, json={"error": {"message": "rejected", "code": "invalid"}})
    outputs = GENERATION if replace else [rejected] * 6
    with saved_story(*outputs, daily=daily, current=replace) as (game_id, user, loop, calls):
        # A restore invalidates every owner, including an anonymous reader.
        anonymous = session_store.put(game_id, loop, language="zh")
        owner = session_store.get(game_id, user)
        assert owner is not None and owner is not anonymous
        removed = []
        counts = []

        def evict():
            counts.append(session_store.remove_game_sessions(game_id))
            removed.extend(snapshots(game_id))

        with before_provider_reply(loop, evict):
            async with client(user) as api:
                path = "regenerate-stream" if replace else "event"
                response = await api.get(f"/api/games/{game_id}/{path}")
        assert calls and counts == [2] and removed
        assert owner.retired and anonymous.retired
        assert not session_store.get_game_sessions(game_id)
        assert "event: error" in response.text and "event: complete" not in response.text
        assert snapshots(game_id) == removed
        error = json.loads(response.text.split("event: error\ndata: ")[1].splitlines()[0])
        assert error["code"] == "STALE_EVENT_REVISION" and error["retryable"] is False
        snapshot = owner.event_generation.current().snapshot_after(-1)
        assert snapshot.failure["code"] == error["code"]
        assert snapshot.status == "failed" and not snapshot.chunks


@pytest.mark.parametrize("daily", [True, False])
async def test_refused_generation_marker_fails_before_spending_on_the_model(daily):
    from tests.test_story_commit_boundaries import refuse_write

    with saved_story(*GENERATION, daily=daily, current=False) as (game_id, user, loop, calls):
        before = snapshots(game_id)
        with refuse_write(game_id):
            async with client(user) as api:
                response = await api.get(f"/api/games/{game_id}/event")
        assert "PERSISTENCE_FAILED" in response.text and "event: complete" not in response.text
        assert not calls and snapshots(game_id) == before
        assert loop.current_event is None and loop.player_state.resume_view is None


@pytest.mark.parametrize("daily", [True, False])
async def test_stale_phase_cannot_spend_after_another_session_saved_a_result(daily):
    with saved_story(*GENERATION, daily=daily, current=False) as (game_id, user, loop, calls):
        other = loop.player_state.model_copy(deep=True)
        other.resume_view = {"phase": "result", "story_text": "已交付结果。"}
        assert get_game_db().save_game_progress(game_id, other)
        initial = snapshots(game_id)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/event-sync")
        assert response.status_code == 409 and not calls
        assert snapshots(game_id) == initial


@pytest.mark.parametrize("daily", [True, False])
async def test_initial_save_without_a_snapshot_accepts_the_first_complete_story(daily, monkeypatch):
    from src.game.game_initializer import GameInitializer

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", str(daily).lower())
    with saved_story(*GENERATION, current=False) as (_, user, source, calls):
        settings = {
            **source.player_state.character_settings,
            "start_date": "1421-04-11",
            "narrative_style_id": "classical",
        }
        loop, game_id = GameInitializer(get_game_db(), language="zh").initialize_game_from_settings(
            settings, "于谦", "核实边关情况", user_id=user
        )
        try:
            loop.set_quality_level("expert", ai_generator=source.ai_generator)
            session_store.put(game_id, loop, user_id=user, language="zh")
            assert not snapshots(game_id)
            async with client(user) as api:
                result = await api.post(f"/api/games/{game_id}/event-sync")
            assert result.status_code == 200 and result.json()["event_description"] == PROSE
            assert len(calls) == 3 and snapshots(game_id)[-1]["current_event_data"] == result.json()
        finally:
            session_store.remove(game_id, user)
            loop.shutdown()


async def test_daily_replacement_rejects_an_event_attached_to_the_wrong_calendar_day():
    with saved_story(*GENERATION) as (game_id, user, loop, calls):
        loop.current_event.story_date = "1421-05-01"
        loop.player_state.current_event_data = loop.current_event.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        before = snapshots(game_id)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/regenerate", json={"language": "zh"})
        assert response.status_code == 409 and not calls
        assert snapshots(game_id) == before


@pytest.mark.parametrize("route", ["regenerate", "regenerate-stream"])
async def test_save_refusal_during_replacement_leaves_a_claimed_prefetch_usable(route, monkeypatch):
    from tests.test_daily_prefetch_commit import _claim, _next_event, _ready
    from tests.test_story_commit_boundaries import refuse_write

    monkeypatch.setenv("ENABLE_DAILY_RECOMMENDED_PREFETCH", "true")
    monkeypatch.setenv("ENABLE_DAILY_RECOMMENDED_TTS_PREFETCH", "false")
    with saved_story(*GENERATION) as (game_id, user, loop, calls):
        task, token = _claim(loop, user)
        before = snapshots(game_id)
        with refuse_write(game_id):
            async with client(user) as api:
                url = f"/api/games/{game_id}/{route}"
                response = (
                    await api.post(url, json={"language": "zh"})
                    if route == "regenerate"
                    else await api.get(url)
                )
        assert response.status_code == 500 or "event: error" in response.text
        assert "已保留原章节" not in response.text and "retained_current" not in response.text
        assert len(calls) == 3 and snapshots(game_id) == before
        assert _ready(task, token, _next_event())


async def test_settlement_timeline_derivatives_do_not_make_the_saved_chapter_stale():
    with saved_story() as (game_id, user, loop, calls):
        loop.player_state.timeline["game_over"] = False
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/event-sync")
        assert response.status_code == 200 and response.json() == loop.current_event.model_dump()
        assert not calls


@pytest.mark.parametrize(
    "daily,field,old,new",
    [
        (False, "story_continuation", "他看见了信使。", "他找到了舆图。"),
        (False, "effects", {"mood": 1}, {"mood": -1}),
        (False, "last_round_full_story", "第一封书信。", "第二封书信。"),
        (True, "choice_option_index", 0, 1),
        (True, "effects_applied", {"mood": 1}, {"mood": -1}),
    ],
)
@pytest.mark.parametrize("during_call", [False, True])
async def test_same_title_and_choice_text_do_not_identify_a_settled_branch(
    daily, field, old, new, during_call
):
    with saved_story(*GENERATION, daily=daily) as (game, user, loop, calls):
        state = loop.player_state
        if daily:
            state.day_history = [dict(day_index=0, story_date="1421-04-10", event_description=ORIGINAL, choice="出城")]
        else:
            state.current_round = 1
            state.round_history = [dict(week=0, round=0, event_description=ORIGINAL, choice="出城")]

        def branch(owner, value):
            if field == "last_round_full_story":
                owner.last_round_full_story = value
            else:
                (owner.day_history if daily else owner.round_history)[0][field] = value
            assert get_game_db().save_game_progress(game, owner)

        branch(state, old)
        newer = state.model_copy(deep=True)

        def change_branch():
            branch(newer, new)

        if not during_call:
            change_branch()
        with before_provider_reply(loop, change_branch if during_call else lambda: None):
            async with client(user) as api:
                reply = await api.post(f"/api/games/{game}/regenerate", json={"language": "zh"})
        assert bool(calls) is during_call
        assert reply.status_code == 409
        assert loop.current_event.event_description == ORIGINAL
        last = snapshots(game)[-1]
        assert last["current_event_data"]["event_description"] == ORIGINAL
        if field == "last_round_full_story":
            assert last[field] == new
        else:
            assert last["day_history" if daily else "round_history"][0][field] == new


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("cursor", [None, "-1", "0"])
async def test_other_round_stays_busy_even_with_a_reconnect_cursor(daily, cursor):
    from src.api.services.event_generation_operation import EventGenerationKey

    with saved_story(daily=daily) as (game_id, user, _loop, calls):
        session = session_store.get(game_id, user)
        active, started = session.event_generation.get_or_create_for_slot(
            EventGenerationKey(game_id=game_id, week=47, round_number=98)
        )
        assert started
        before = snapshots(game_id)
        async with client(user) as api:
            result = await api.get(
                f"/api/games/{game_id}/regenerate-stream",
                headers={} if cursor is None else {"Last-Event-ID": cursor},
            )
        assert result.text.count("event: error") == 1
        assert "generation already running" in result.text
        assert "STALE_EVENT_REVISION" not in result.text and "event: story" not in result.text
        assert active.status == "running" and session.event_generation.current() is active
        assert not calls and snapshots(game_id) == before


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("field", ["relationships", "characters", "items", "landmarks"])
@pytest.mark.parametrize("conflict", [False, True])
def test_generation_merges_disjoint_entities_and_fences_same_key(daily, field, conflict):
    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.services.generation_snapshot import GenerationSnapshot

    def value(name, affinity):
        return affinity if field == "relationships" else {"name": name, "affinity": affinity}

    with saved_story(daily=daily) as (game_id, user, loop, calls):
        saved = get_game_db()
        initial = getattr(loop.player_state, field)
        initial["老友"] = value("老友", 40)
        initial["故人"] = value("故人", 45)
        assert saved.save_game_progress(game_id, loop.player_state)
        session = session_store.get(game_id, user)
        transaction = GenerationSnapshot.start(loop, game_id, session)
        candidate = transaction.draft.player_state
        pending = getattr(candidate, field)
        pending["乙"] = value("乙", 56)
        pending.pop("故人")
        updated = loop.player_state.model_copy(deep=True)
        changes = getattr(updated, field)
        changes["甲"] = value("甲", 39)
        changes["老友"] = value("老友", 41)
        if conflict:
            changes["乙"] = value("乙", 42)
        assert saved.save_game_progress(game_id, updated)
        initial["丙"] = value("丙", 47)
        initial["老友"] = value("老友", 41)
        before = snapshots(game_id)
        if conflict:
            with pytest.raises(EventGenerationConflict):
                transaction.save(candidate)
            assert snapshots(game_id) == before
            assert "乙" not in initial and "故人" in initial
        else:
            assert transaction.save(candidate)
            expected = {k: value(k, v) for k, v in (("甲", 39), ("乙", 56), ("丙", 47), ("老友", 41))}
            assert snapshots(game_id)[-1][field] == getattr(loop.player_state, field) == expected
        assert not calls


@pytest.mark.parametrize("with_digest", [False, True])
@pytest.mark.parametrize("cursor,finished", [(None, False), (0, False), (0, True)])
def test_regeneration_cannot_join_or_replay_daily_choice_recovery(with_digest, cursor, finished):
    from src.ai.models import RecoverableGameEvent
    from src.api.routers.gameplay.sse_helpers import get_or_start_regeneration
    from src.api.services.event_generation_operation import EventGenerationConflict, EventGenerationKey
    from src.game.story_edit import story_source_digest

    with saved_story() as (game_id, user, loop, calls):
        original = loop.current_event
        pending = RecoverableGameEvent(**dict(original.model_dump(), options=[]))
        digest = story_source_digest(pending)
        session = session_store.get(game_id, user)
        key = EventGenerationKey(
            game_id, 0, 1, stage="daily", resolved_mode="generate_missing",
            base_event_id=pending.event_id, base_revision=pending.revision, source_digest=digest,
        )
        active, started = session.event_generation.get_or_create_for_slot(key)
        assert started
        if finished:
            active.complete(original)
        else:
            loop.current_event = pending
            loop.player_state.current_event_data = pending.model_dump()
        assert session.event_generation.get_or_create_for_slot(key) == (active, False)
        before = snapshots(game_id)
        with pytest.raises(EventGenerationConflict):
            get_or_start_regeneration(
                loop, game_id, session, cursor, source_digest=digest if with_digest else None,
            )
        assert session.event_generation.current() is active
        assert snapshots(game_id) == before and not calls
