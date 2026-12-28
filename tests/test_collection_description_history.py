"""Extraction may use only the chapter fragments still present in the story."""

import asyncio
from copy import deepcopy

import pytest

from src.api.session_store import session_store
from tests import collection_text_fixture as fx
from tests.test_collection_descriptions import CREATE, ITEM, LANDMARK, start

slow_models = fx.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("live", [True, False], ids=["live", "saved"])
@pytest.mark.parametrize("change", ["description", "continuation", "removed"])
async def test_creation_rechecks_actual_model_input_before_publication(slow_models, live, change):
    started, release, expired = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        player.round_history[0]["story_continuation"] = "旧桥边。"
        fx.save(game, player.to_dict())
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, CREATE))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                saved = fx.latest(game)
                history = player.round_history if live else saved["round_history"]
                if change == "removed":
                    history.clear()
                elif change == "continuation":
                    history[0]["story_continuation"] = "船头。"
                else:
                    history[0]["event_description"] = "友人放走了纸鸢。"
                if not live:
                    fx.save(game, saved)
                before = deepcopy(player.to_dict())
            finally:
                release.set()
                response = await pending
        assert not expired.is_set() and response.status_code == 409
        assert fx.latest(game) == saved and player.to_dict() == before


async def test_changed_history_rejected_before_billing_and_retry_released(slow_models):
    started, release, _ = slow_models
    release.set()
    with fx.reader() as (game, _, auth):
        async with fx.asgi(auth) as client:
            saved = fx.latest(game)
            fx.save(game, {**saved, "round_history": []})
            assert (await start(client, game, CREATE)).status_code == 409
            assert not started.is_set() and "纸鸢" not in fx.latest(game)["items"]
            fx.save(game, saved)
            assert (await start(client, game, CREATE)).status_code == 200
            assert started.is_set()


@pytest.mark.parametrize("change", ["append", "metadata", "unrelated", "truncated", "sixth"])
async def test_only_prompt_fragments_are_protected(slow_models, change):
    started, release, _ = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        player.round_history.extend(
            [{"event_description": "夜色渐深。"}]
            + [{"story_continuation": f"纸鸢{i}"} for i in range(5 if change == "sixth" else 0)]
        )
        player.round_history[0]["event_description"] += "风" * 800
        fx.save(game, player.to_dict())
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, CREATE))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                if change == "append":
                    player.round_history.append({"event_description": "又见纸鸢。"})
                elif change == "metadata":
                    player.round_history[0]["summary"] = "重写摘要。"
                elif change == "unrelated":
                    player.round_history[1]["event_description"] = "清晨。"
                elif change == "truncated":
                    player.round_history[0]["event_description"] += "尾声。"
                else:
                    player.round_history[-1]["story_continuation"] = "第六只纸鸢。"
                fx.save(game, player.to_dict())
            finally:
                release.set()
                response = await pending
        saved = fx.latest(game)
        assert response.status_code == 200
        assert saved["round_history"] == player.round_history
        assert saved["items"]["纸鸢"]["description_generated"]


@pytest.mark.parametrize("action", [ITEM, LANDMARK])
async def test_existing_entry_description_never_read_chapter_history(slow_models, action):
    started, release, _ = slow_models
    with fx.reader() as (game, _, auth):
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, action))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                fx.save(game, {**fx.latest(game), "round_history": []})
            finally:
                release.set()
                response = await pending
        assert response.status_code == 200
        assert fx.latest(game)["round_history"] == []
