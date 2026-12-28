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
            assert left.json()["player_name"] == loop.player_state.player_name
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
            assert (await api.get(f"/api/games/{game}")).status_code == 200
            restored = session_store.get(game, user).game_loop
            try:
                assert restored.player_state.day_history[0]["event_description"] == "这次他选择了留下。"
                restored.set_quality_level("expert", ai_generator=loop.ai_generator)
                assert (await api.get(url)).json()["summary"] == FRAGMENT[0]
            finally:
                restored.shutdown()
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
            assert session_store.get(game, user) is None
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


async def test_cold_load_projects_characters_like_a_live_game_without_persisting_defaults():
    from src.game.game_loop import GameLoop

    with saved_story(REPLY, current=False) as (game, user, loop, requests):
        loop.player_state.characters = {}
        loop.player_state.character_settings["relationships"] = {
            "key_people": [{"name": "阿明", "relationship": "父亲"}],
        }
        finish_game(game, loop)
        assert session_store.remove(game, user)
        restored = GameLoop(language="zh", ai_generator=loop.ai_generator)
        restored.load_game(get_game_db().load_saved_game(game, user))
        session_store.put(game, restored, user_id=user)
        try:
            async with client(user) as api:
                response = await api.get(f"/api/games/{game}/ending")
                assert response.status_code == 200
                assert response.json()["final_stats"]["relationships"] == {"阿明": 50}
                assert session_store.remove(game, user)
                cached = await api.get(f"/api/games/{game}/ending")
                assert cached.json() == response.json()
                assert len(requests) == 1
                assert not get_game_db().load_saved_game(game, user)["characters"]
        finally:
            restored.shutdown()
            session = session_store.get(game, user)
            if session:
                session.game_loop.shutdown()


async def test_rewind_in_another_worker_stops_long_review_after_current_part():
    with saved_story(*([FRAGMENT] * 4), current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)

        def supersede():
            newer = loop.player_state.model_copy(deep=True)
            newer.day_history[-1]["event_description"] = "他下了城楼。"
            assert get_game_db().save_game_progress(game, newer)

        with before_provider_reply(loop, supersede):
            async with client(user) as api:
                response = await api.get(f"/api/games/{game}/ending")
        assert response.status_code == 409 and not saved_endings(game)
        assert session_store.get(game, user) is None
        assert len(calls) == 1


async def test_empty_archive_cannot_generate_or_persist_an_invented_ending():
    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        loop.player_state.day_history = []
        assert get_game_db().save_game_progress(game, loop.player_state)
        async with client(user) as api:
            response = await api.get(f"/api/games/{game}/ending")
        assert response.status_code >= 400
        assert not calls and not saved_endings(game)


@pytest.mark.parametrize("refusal", [
    "由于缺少材料，我无法提供总结。",
    "信息不足，无法准确生成你的人生回顾。",
    "我没有收到任何故事材料，请提供更多背景。",
    "There isn't enough information to write a summary.",
])
async def test_polite_refusal_never_replaces_an_ending_or_clears_the_active_save(refusal):
    with saved_story((refusal, "stop"), REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        database = get_game_db()
        database.set_active_game(user, game)
        async with client(user) as api:
            url = f"/api/games/{game}/ending"
            assert (await api.get(url)).status_code == 503
            assert not saved_endings(game)
            assert database.get_active_game(user) == game
            assert (await api.get(url)).json()["summary"] == REPLY[0]
            assert len(calls) == 2


async def test_opening_cached_ending_clears_only_its_save_while_polling_is_read_only():
    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        database = get_game_db()
        url = f"/api/games/{game}/ending"
        async with client(user) as api:
            api.headers["Prefer"] = "respond-async"
            first = await api.get(url)
            final = await await_ending(api, url, first)
            assert final.status_code == 200
            database.set_active_game(user, game)
            poll = await api.get(url, params={"job_id": first.json()["job_id"]})
            assert poll.json() == final.json() and database.get_active_game(user) == game
            reopened = await api.get(url)
            assert reopened.json() == final.json() and database.get_active_game(user) is None
            assert len(calls) == 1


@pytest.mark.parametrize("timing", ["before_reply", "after_reply"])
async def test_late_collection_extraction_refreshes_the_card_without_regenerating_the_story(timing):
    from src.api.services.daily_worker_save import save_daily_enrichment
    from src.game.daily_enrichment import apply_daily_enrichment
    from src.game.game_loop import GameLoop

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        loop.player_state.day_history[-1]["postprocessing_status"] = "pending"
        assert get_game_db().save_game_progress(game, loop.player_state)
        worker = GameLoop(language="zh", ai_generator=loop.ai_generator)
        worker.game_id = game
        worker.player_state = loop.player_state.model_copy(deep=True)

        def enrich():
            state = worker.player_state
            record = state.day_history[-1]
            apply_daily_enrichment(state, record, {}, {}, {
                "items": [{"name": name} for name in ("铜钥匙", "小刀", "手帕", "黄铜尺", "木簪")],
                "characters": [{"name": "张三"}],
            })
            record["postprocessing_status"] = "complete"
            assert save_daily_enrichment(worker, game)
            assert len(worker.player_state.items) == 5

        try:
            url = f"/api/games/{game}/ending"
            async with client(user) as api:
                if timing == "before_reply":
                    with before_provider_reply(loop, enrich):
                        response = await api.get(url)
                else:
                    assert (await api.get(url)).status_code == 200
                    enrich()
                    response = await api.get(url)
                assert response.status_code == 200, response.text[:130]
                result = response.json()
                assert "张三" in result["final_stats"]["relationships"]
                assert any(a["id"] == "collector" for a in result["achievements"]["list"])
                assert (await api.get(url)).json() == result
                assert not loop.player_state.items and len(calls) == 1
                assert saved_endings(game)[0].achievements == result["achievements"]
        finally:
            worker.shutdown()


async def test_long_ending_yields_a_worker_after_each_window(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from src.services import life_summary

    with saved_story(FRAGMENT, FRAGMENT, FRAGMENT, REPLY, current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)
        started, resume = Event(), Event()

        def hold_first_response():
            started.set()
            assert resume.wait(4)

        with ThreadPoolExecutor(max_workers=1) as pool, before_provider_reply(loop, hold_first_response):
            monkeypatch.setattr(life_summary, "_workers", pool)
            async with client(user) as api:
                url = f"/api/games/{game}/ending"
                initial = await api.get(url, headers={"Prefer": "respond-async"})
                try:
                    assert await asyncio.to_thread(started.wait, 3)
                    short_job = asyncio.get_running_loop().run_in_executor(pool, lambda: len(calls))
                finally:
                    resume.set()
                response = await await_ending(api, url, initial)
                assert response.status_code == 200 and len(calls) == 4
                assert await short_job == 1


async def test_anonymous_explicit_retry_reuses_successful_windows_only_in_this_session():
    import httpx

    from src.api.main import app

    refusal = ("信息不足，无法准确生成你的人生回顾。", "stop")
    replies = [FRAGMENT, refusal, refusal, FRAGMENT, FRAGMENT, REPLY, REPLY]
    with saved_story(*replies, current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)
        assert session_store.remove(game, user)
        with SessionLocal.begin() as db:
            db.get(Game, game).user_id = None
        session_store.put(game, loop, user_id=None, language="zh")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as api:
                url = f"/api/games/{game}/ending"
                assert (await api.get(url)).status_code == 503
                assert not saved_endings(game) and len(calls) == 3
                assert (await api.get(url)).json()["summary"] == REPLY[0]
                assert len(calls) == 6
                assert calls[0][0]["messages"] != calls[3][0]["messages"]
        finally:
            session_store.remove(game, None)


async def test_english_manual_summary_can_feed_an_english_ending_but_not_a_chinese_review():
    from tests.test_segmented_life_summary import finish

    english = ("He kept the old letters.", "stop")
    with saved_story(*([english] * 5 + [FRAGMENT] * 4), current=False) as (game, user, loop, calls):
        finish_game(game, loop, long=True)
        loop.language = "en"
        session_store.put(game, loop, user_id=user, language="en")
        url = f"/api/games/{game}/summary"
        async with client(user) as api:
            api.headers["Prefer"] = "respond-async"
            first = await api.post(url, json={"weeks": None})
            manual = await finish(api, url, first)
            assert manual["summary_text"] == english[0] and len(calls) == 4
            assert all("factual life reviews" in payload["messages"][0]["content"] for payload, _ in calls)
            assert "final life" in calls[-1][0]["messages"][-1]["content"].lower()
            ending = f"/api/games/{game}/ending"
            final = await await_ending(api, ending, await api.get(ending))
            assert final.status_code == 200 and len(calls) == 5
            assert final.json()["summary"] == english[0]
            loop.language = "zh"
            session_store.put(game, loop, user_id=user, language="zh")
            outdated = await api.get(url + "/" + first.json()["job_id"])
            assert outdated.status_code == 409
            chinese = await finish(api, url, await api.post(url, json={"weeks": None}))
            assert chinese["summary_text"] == FRAGMENT[0] and len(calls) == 9
