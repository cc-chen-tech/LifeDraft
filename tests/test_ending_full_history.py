"""Run the final review through HTTP, the real SDK transport and a persisted save."""

import asyncio

import pytest
from sqlalchemy import select

from src.api.session_store import session_store
from src.database.models import Ending, Game, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from tests.story_commit_fixture import isolated_story_settings, saved_story  # noqa: F401
from tests.story_snapshot_fixture import before_provider_reply, client, db_engine  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
REPLY = ("他带着城楼上的记忆告别了旧友。", "stop")
FRAGMENT = ("他与旧友重逢。", "stop")


def finish_game(game, loop, *, long=False):
    state = loop.player_state
    state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=672)
    state.day_history = [
        {
            "day_index": day, "event_id": f"settled-{day}",
            "event_description": f"原文开始[{day}]" + ("旧信。" * 4300 if long else "看信。") + f"原文结束[{day}]",
            "choice": f"寄给老友[{day}]", "transition_text": f"封好信封[{day}]",
            "effects_applied": {"mood": 1}, "postprocessing_status": "complete",
        }
        for day in (0, 342, 671)
    ]
    assert get_game_db().save_game_progress(game, state)
    assert loop.is_game_over()


def saved_endings(game):
    with SessionLocal() as db:
        return list(db.scalars(select(Ending).where(Ending.game_id == game)))


async def await_ending(api, url, first):
    assert first.status_code == 202, first.text[:200]
    job = first.json()["job_id"]
    async with asyncio.timeout(10):
        while True:
            response = await api.get(url, params={"job_id": job})
            if response.status_code != 202:
                return response
            assert response.json()["job_id"] == job
            await asyncio.sleep(0.01)


async def test_concurrent_open_and_session_restore_reuse_one_ending_and_leave_other_game_active():
    with saved_story(*([REPLY] * 4), current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        database = get_game_db()
        other = database.create_game(language="zh", user_id=user)
        database.set_active_game(user, other)
        url = f"/api/games/{game}/ending"
        async with client(user) as api:
            left, right = await asyncio.gather(api.get(url), api.get(url))
            assert left.status_code == right.status_code == 200
            assert left.json() == right.json()
            assert left.json()["summary"] == REPLY[0]
            assert len(calls) == 1
            assert database.get_active_game(user) == other
            assert session_store.remove(game, user)
            session_store.put(game, loop, user_id=user, language="zh")
            restored = await api.get(url)
            assert restored.json() == left.json() and len(calls) == 1
            assert database.get_active_game(user) == other
            assert set(restored.json()["final_stats"]) == {"energy", "mood", "knowledge", "relationships"}
            assert len(saved_endings(game)) == 1


async def test_full_ending_reuses_only_valid_manual_segments_and_polls_are_read_only():
    from tests.test_segmented_life_summary import finish

    with saved_story(*([FRAGMENT] * 4 + [REPLY]), current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)
        database = get_game_db()
        database.set_active_game(user, game)
        url = f"/api/games/{game}/ending"
        manual = f"/api/games/{game}/summary"
        async with client(user) as api:
            api.headers["Prefer"] = "respond-async"
            first = await api.post(manual, json={"weeks": None})
            result = await finish(api, manual, first)
            assert result["story_count"] == 3 and len(calls) == 4
            assert (await api.get(url, params={"job_id": "missing"})).status_code == 404
            initial = await api.get(url)
            async with client(user + 1) as stranger:
                status = await stranger.get(url, params={"job_id": initial.json()["job_id"]})
                assert status.status_code == 404
            response = await await_ending(api, url, initial)
            assert response.status_code == 200 and response.json()["summary"] == REPLY[0]
            assert database.get_active_game(user) is None
            assert response.json()["life_review"]["total_decisions"] == 3
            assert len(calls) == 5
            assert calls[-1][0]["messages"][-1]["content"].count(FRAGMENT[0]) == 3
            assert len(saved_endings(game)) == 1


async def test_same_slot_new_story_replaces_an_old_ending_but_stale_worker_cannot_commit():
    with saved_story(REPLY, FRAGMENT, FRAGMENT, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        database = get_game_db()
        url = f"/api/games/{game}/ending"
        async with client(user) as api:
            assert (await api.get(url)).json()["summary"] == REPLY[0]
            loop.player_state.day_history[0]["event_description"] = "这次他选择了离开。"
            assert database.save_game_progress(game, loop.player_state)
            database.set_active_game(user, game)

            def supersede():
                newer = loop.player_state.model_copy(deep=True)
                newer.day_history[0]["event_description"] = "这次他选择了留下。"
                assert database.save_game_progress(game, newer)

            with before_provider_reply(loop, supersede):
                stale = await api.get(url)
            assert stale.status_code == 409
            assert database.get_active_game(user) == game
            assert saved_endings(game)[0].summary == REPLY[0]
            loop.player_state.day_history[0]["event_description"] = "这次他选择了留下。"
            assert (await api.get(url)).json()["summary"] == FRAGMENT[0]
            (latest,) = saved_endings(game)
            assert latest.summary == FRAGMENT[0] and len(calls) == 3
            with SessionLocal() as db:
                assert db.get(Game, game).ending_summary == latest.summary
            assert database.get_active_game(user) is None


async def test_refused_part_is_retryable_and_never_persists_a_partial_review():
    bad = ("抱歉，我不能总结。", "stop")
    with saved_story(FRAGMENT, bad, bad, FRAGMENT, FRAGMENT, REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)
        url = f"/api/games/{game}/ending"
        async with client(user) as api:
            api.headers["Prefer"] = "respond-async"
            failed = await await_ending(api, url, await api.get(url))
            assert failed.status_code == 503
            assert not saved_endings(game)
            assert len(calls) == 3
            second = await await_ending(api, url, await api.get(url))
            assert second.status_code == 200 and second.json()["summary"] == REPLY[0]
            assert len(calls) == 6
            successful = "\n".join(calls[i][0]["messages"][-1]["content"] for i in (0, 3, 4))
            for day in (0, 342, 671):
                for label in ("原文开始", "原文结束", "寄给老友", "封好信封"):
                    assert successful.count(f"{label}[{day}]") == 1


async def test_completed_poll_never_publishes_after_a_different_saved_branch_wins():
    with saved_story(REPLY, current=False) as (game, user, loop, requests):
        finish_game(game, loop)
        url = f"/api/games/{game}/ending"
        async with client(user) as api:
            api.headers["Prefer"] = "respond-async"
            first = await api.get(url)
            assert (await await_ending(api, url, first)).status_code == 200
            updated = loop.player_state.model_copy(deep=True)
            updated.day_history[-1]["choice"] = "留下书信"
            assert get_game_db().save_game_progress(game, updated)
            response = await api.get(url, params={"job_id": first.json()["job_id"]})
            assert response.status_code == 409
            assert len(requests) == 1


async def test_failed_ending_insert_rolls_back_game_and_active_save_together(db_engine):
    from sqlalchemy import text

    with saved_story(REPLY, current=False) as (game, user, loop, _):
        finish_game(game, loop)
        database = get_game_db()
        database.set_active_game(user, game)
        with db_engine.begin() as db:
            db.execute(text("CREATE TRIGGER fail_ending BEFORE INSERT ON endings BEGIN "
                            "SELECT RAISE(ABORT, 'insert failed'); END"))
        async with client(user) as api:
            result = await api.get(f"/api/games/{game}/ending")
            assert result.status_code == 503
        assert database.get_active_game(user) == game
        assert database.get_game(game, user).ending_summary is None and not saved_endings(game)
