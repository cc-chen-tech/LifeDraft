"""Manual summaries must still describe the saved story at delivery time."""

import asyncio

import pytest

from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from tests.story_commit_fixture import isolated_story_settings, saved_story  # noqa: F401
from tests.story_snapshot_fixture import before_provider_reply, db_engine  # noqa: F401
from tests.test_segmented_life_summary import client_for, finish

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("isolated_story_settings")]
REPLY = ("小云寄出了家书。", "stop")


def settle(game, loop, count=1):
    state = loop.player_state
    state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=count)
    state.day_history = [
        {"day_index": index, "event_id": f"day:{index}", "story_date": f"1421-04-{10 + index}",
         "event_description": "小云惦记远方的母亲。" * (1300 if count > 1 else 1),
         "choice": "寄出家书。", "postprocessing_status": "complete"}
        for index in range(count)
    ]
    assert get_game_db().save_game_progress(game, state)


def replace_in_other_session(game, loop):
    saved = loop.player_state.model_copy(deep=True)
    saved.day_history[0]["choice"] = "将家书留在抽屉里。"
    assert get_game_db().save_game_progress(game, saved)


async def test_completed_poll_checks_the_persisted_history_even_if_session_is_unchanged():
    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            assert (await finish(api, url, first))["summary_text"] == REPLY[0]
            replace_in_other_session(game, loop)
            response = await api.get(url + "/" + first.json()["job_id"])
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "stale_life_summary"
            assert len(calls) == 1


@pytest.mark.parametrize("cached", [True, False])
async def test_stale_session_cannot_resubmit_a_changed_save(cached):
    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            if cached:
                await finish(api, url, await api.post(url, json={"weeks": None}))
            replace_in_other_session(game, loop)
            response = await api.post(url, json={"weeks": None})
            assert response.status_code == 409, response.text
            assert len(calls) == int(cached)


@pytest.mark.parametrize("sync", [True, False])
async def test_replaced_save_stops_reduction_after_the_current_provider_call(sync):
    with saved_story(*[REPLY] * 6, current=False) as (game, user, loop, calls):
        settle(game, loop, 3)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api, asyncio.timeout(12):
            if sync:
                api.headers.pop("Prefer")
            with before_provider_reply(loop, lambda: replace_in_other_session(game, loop)):
                response = await api.post(url, json={"weeks": None})
                if not sync:
                    assert response.status_code == 202
                    await session_store.get(game, user).life_summary.task
                    response = await api.get(url + "/" + response.json()["job_id"])
            assert len(calls) == 1
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "stale_life_summary"


async def test_newer_enrichment_of_same_story_keeps_the_result():
    with saved_story(*[REPLY] * 4, current=False) as (game, user, loop, calls):
        settle(game, loop, 3)
        url = f"/api/games/{game}/summary"

        def enrich():
            copy = loop.player_state.model_copy(deep=True)
            copy.day_history[0]["summary"] = "事后补记的摘要。"
            copy.items["旧书"] = {"name": "旧书"}
            assert get_game_db().save_game_progress(game, copy)

        async with client_for(user) as api:
            with before_provider_reply(loop, enrich):
                response = await finish(api, url, await api.post(url, json={"weeks": None}))
            assert response["summary_text"] == REPLY[0]
            assert len(calls) == 4
            assert (await finish(api, url, await api.post(url, json={"weeks": None}))) == response
            assert len(calls) == 4


@pytest.mark.parametrize("migrate", [False, True])
async def test_legacy_round_text_and_choice_survive_loading_and_migration(monkeypatch, migrate):
    from src.game.ending_history import review_history
    from src.game.daily_enrichment import summary_window

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", str(migrate).lower())
    original = "小云取出家书。" + "旧时往事。" * 70 + "信末还有一首诗。"
    with saved_story(REPLY, current=False, daily=False) as (game, user, loop, calls):
        state = loop.player_state.model_copy(deep=True)
        state.timeline = None
        state.timeline_version = 1
        state.round_history = [
            {"week": 0, "round": 0, "story_text": original, "choice_text": "寄出家书。"},
        ]
        state.decision_history = [{"week": 0, "round": 0, "event": original[:200]}]
        database = get_game_db()
        assert database.save_game_progress(game, state)
        loop.load_game(database.load_saved_game(game, user), resume_workers=False)
        assert bool(loop.player_state.timeline) is migrate
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            result = await finish(api, url, await api.post(url, json={"weeks": None}))
        assert result["story_count"] == len(calls) == 1
        prompt = calls[0][0]["messages"][-1]["content"]
        assert prompt.count(original) == prompt.count("寄出家书。") == 1
        (chapter,) = review_history(loop.player_state)
        assert (chapter["story_text"], chapter["choice_text"]) == (original, "寄出家书。")
        if migrate:
            (day,), _ = summary_window(loop.player_state, 0, 27, False)
            assert (day["event_description"], day["choice"]) == (original, "寄出家书。")


async def test_only_settled_chapters_enter_manual_period_and_ending_reviews():
    from src.game.daily_enrichment import summary_window
    from src.game.ending_history import review_days, review_history

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        state = loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=2)
        state.day_history[0]["postprocessing_status"] = "pending"
        state.day_history.extend([
            {"day_index": 1, "event_description": "已经撤回的分支。", "status": "superseded"},
            {"day_index": 2, "event_description": "还没有选择的今天。"},
            {"day_index": 3, "event_description": "预生成的明天。"},
        ])
        assert get_game_db().save_game_progress(game, state)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            result = await finish(api, url, await api.post(url, json={"weeks": None}))
        assert result["story_count"] == len(calls) == 1
        prompt = calls[0][0]["messages"][-1]["content"]
        assert "寄出家书。" in prompt
        assert all(day["event_description"] not in prompt for day in state.day_history[1:])
        assert [row["day_index"] for row in review_history(state)] == [0]
        assert review_days(state) == 2
        assert summary_window(state, 0, 27, False)[0] == state.day_history[:1]


@pytest.mark.parametrize("poll", [False, True])
async def test_reloading_after_a_stale_result_recovers_the_updated_story(poll):
    updated = "小云将家书留在抽屉里。"
    with saved_story(REPLY, (updated, "stop"), current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            path = url + "/" + first.json()["job_id"]
            await finish(api, url, first)
            replace_in_other_session(game, loop)
            stale = await api.get(path) if poll else await api.post(url, json={"weeks": None})
            assert stale.status_code == 409
            assert session_store.get(game, user) is None
            assert (await api.get(path)).status_code == 404
            assert session_store.get(game, user) is None
            assert (await api.get(f"/api/games/{game}")).status_code == 200
            loaded = session_store.get(game, user).game_loop
            try:
                assert loaded is not loop and len(calls) == 1
                assert loaded.player_state.day_history[0]["choice"] == "将家书留在抽屉里。"
                loaded.set_quality_level("expert", ai_generator=loop.ai_generator)
                result = await finish(api, url, await api.post(url, json={"weeks": None}))
                assert result["summary_text"] == updated
                prompt = calls[-1][0]["messages"][-1]["content"]
                assert "将家书留在抽屉里。" in prompt and "寄出家书。" not in prompt
                assert len(calls) == 2
            finally:
                loaded.shutdown()


async def test_stale_task_cannot_remove_a_newly_attached_loop(monkeypatch):
    from src.api.services.life_summary_source import LifeSummarySource
    from src.game.game_loop import GameLoop

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            await finish(api, url, first)
            replace_in_other_session(game, loop)
            replacement = GameLoop(ai_generator=loop.ai_generator)
            replacement.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
            original = LifeSummarySource.saved

            def switch_during_check(source, *, fresh=False):
                result = original(source, fresh=fresh)
                session_store.put(game, replacement, user_id=user)
                return result

            try:
                monkeypatch.setattr(LifeSummarySource, "saved", switch_during_check)
                assert (await api.get(url + "/" + first.json()["job_id"])).status_code == 409
                assert session_store.get(game, user).game_loop is replacement
                assert len(calls) == 1
            finally:
                replacement.shutdown()


async def test_transient_save_read_error_does_not_publish_or_discard_progress(monkeypatch):
    from sqlalchemy.exc import OperationalError
    from src.api.services.life_summary_source import LifeSummarySource

    def unavailable(*args, **kwargs):
        raise OperationalError("read", {}, Exception("temporarily unavailable"))

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            await finish(api, url, first)
            path = url + "/" + first.json()["job_id"]
            with monkeypatch.context() as patch:
                patch.setattr(LifeSummarySource, "saved", unavailable)
                assert (await api.get(path)).status_code == 503
                assert (await api.post(url, json={"weeks": None})).status_code == 503
                assert session_store.get(game, user).game_loop is loop
            assert (await api.get(path)).json()["summary_text"] == REPLY[0]
            assert len(calls) == 1


async def test_confirmed_rewind_to_identical_words_still_invalidates_the_old_job():
    from src.database.save_point_repository import SavePointRepository
    from src.game.state import PlayerState

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        database = get_game_db()
        point = database.create_save_point(game, user, loop.player_state)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            await finish(api, url, first)
            source, data = SavePointRepository().select_save_point(point, user)
            restored = PlayerState.from_dict(data)
            assert database.save_game_progress(game, restored, restore=source)
            assert restored.day_history == loop.player_state.day_history
            assert restored.save_branch != loop.player_state.save_branch
            assert (await api.get(url + "/" + first.json()["job_id"])).status_code == 409
            assert len(calls) == 1


async def test_in_place_correction_of_the_same_snapshot_is_checked_on_delivery():
    from src.database.models import GameState, SessionLocal

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as api:
            first = await api.post(url, json={"weeks": None})
            await finish(api, url, first)
            with SessionLocal.begin() as db:
                row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                row.state_json = {**row.state_json, "day_history": []}
            assert (await api.get(url + "/" + first.json()["job_id"])).status_code == 409
            assert len(calls) == 1


async def test_stale_summary_cleanup_cannot_discard_a_pending_rewind():
    from src.api.services.life_summary_source import LifeSummarySource, discard_stale_session
    from src.api.services.save_point_preview import open_preview

    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        point = get_game_db().create_save_point(game, user, loop.player_state, "寄出家书")
        url = f"/api/games/{game}"
        async with client_for(user) as api:
            first = await api.post(url + "/summary", json={"weeks": None})
            await finish(api, url + "/summary", first)
            replace_in_other_session(game, loop)
            pending = open_preview(point, user)
            try:
                source = LifeSummarySource.capture(game, user, None, pending.game_loop.player_state)
                assert not source.saved(fresh=True)
                discard_stale_session(pending, pending.game_loop, source.matches)
                assert session_store.get(game, user) is pending
                assert (await api.get(url + "/summary/" + first.json()["job_id"])).status_code == 404
                for reply in (await api.post(url + "/summary", json={"weeks": None}), await api.get(url + "/ending")):
                    assert reply.status_code == 409
                    assert reply.json()["detail"] == "save_point_confirmation_required"
                assert len(calls) == 1
                confirm = await api.post(url + "/confirm-save-point", headers={"If-Match": pending.preview.etag})
                assert confirm.status_code == 200
            finally:
                pending.game_loop.shutdown()


def rewind_save(game, user, loop):
    from src.database.save_point_repository import SavePointRepository
    from src.game.state import PlayerState

    database = get_game_db()
    point = database.create_save_point(game, user, loop.player_state)
    source, data = SavePointRepository().select_save_point(point, user)
    restored = PlayerState.from_dict(data)
    assert database.save_game_progress(game, restored, restore=source)
    assert restored.save_branch
    return restored


@pytest.mark.parametrize("review", ["summary", "ending"])
async def test_an_old_tab_cannot_start_a_review_on_another_confirmed_branch(review):
    from tests.test_ending_full_history import REPLY as ending_reply, await_ending, finish_game

    with saved_story(ending_reply, current=False) as (game, user, loop, calls):
        finish_game(game, loop)
        restored = rewind_save(game, user, loop)
        loop.player_state = restored
        url = f"/api/games/{game}/{review}"
        async with client_for(user) as api:
            async def request(branch):
                headers = {"X-Story-Source-Branch": branch}
                if review == "summary":
                    return await api.post(url, json={"weeks": None}, headers=headers)
                return await api.get(url, headers=headers)

            stale = await request("original")
            assert stale.status_code == 409
            assert stale.json()["detail"] == ("stale_life_summary" if review == "summary" else "stale_ending")
            assert (await request("bad-branch")).status_code == 400
            assert session_store.get(game, user).game_loop is loop and not calls
            accepted = await request(restored.save_branch)
            if review == "summary":
                assert (await finish(api, url, accepted))["summary_text"] == ending_reply[0]
            else:
                assert (await await_ending(api, url, accepted)).json()["summary"] == ending_reply[0]
            assert len(calls) == 1


@pytest.mark.parametrize("review", ["summary", "ending"])
async def test_current_tab_can_reload_after_hitting_a_worker_from_before_the_rewind(review):
    with saved_story(REPLY, current=False) as (game, user, loop, calls):
        settle(game, loop)
        restored = rewind_save(game, user, loop)
        url = f"/api/games/{game}"
        async with client_for(user) as api:
            headers = {"X-Story-Source-Branch": restored.save_branch}
            if review == "summary":
                response = await api.post(url + "/summary", json={"weeks": None}, headers=headers)
            else:
                response = await api.get(url + "/ending", headers=headers)
            assert response.status_code == 409
            assert session_store.get(game, user) is None
            assert (await api.get(url)).status_code == 200
            loaded = session_store.get(game, user).game_loop
            try:
                assert loaded.player_state.save_branch == restored.save_branch and not calls
            finally:
                loaded.shutdown()
