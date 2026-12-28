"""Use independent SQLite transactions to reproduce delete and recreate while waiting."""

import asyncio
from copy import deepcopy

import pytest

from src.api.session_store import session_store
from src.database.models import GameState, SessionLocal
from src.database.singletons import get_game_db
from src.database.state_repository import StateRepository
from tests import collection_text_fixture as fx
from tests.test_collection_descriptions import ITEM, LANDMARK, CREATE, start

slow_models = fx.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("action", [ITEM, LANDMARK, CREATE])
@pytest.mark.parametrize("change", ["recreate", "unrelated", "pruned"])
async def test_intervening_save_cannot_hide_recreated_target(slow_models, action, change):
    started, release, expired = slow_models
    field, name, _ = (action if action != CREATE else "items/纸鸢/new").split("/")
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        original = deepcopy(player.to_dict())
        saved = fx.latest(game)
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, action))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                intermediate = deepcopy(saved)
                target = "无关" if change == "unrelated" else name
                if target in intermediate[field]:
                    del intermediate[field][target]
                    intermediate["collection_exclusions"] = {field: [target]}
                else:
                    intermediate[field][target] = {"name": target}
                fx.save(game, intermediate)
                saved["round_history"].append({"event_description": "又过一日。"})
                saved["items"]["新书"] = {"name": "新书"}
                fx.save(game, saved)
                if change == "pruned":
                    with SessionLocal.begin() as db:
                        current = (
                            db.query(GameState)
                            .filter_by(game_id=game)
                            .order_by(GameState.state_id.desc())
                            .first()
                        )
                        db.query(GameState).filter(
                            GameState.game_id == game, GameState.state_id < current.state_id
                        ).delete(synchronize_session=False)
            finally:
                release.set()
                response = await pending
        assert not expired.is_set()
        if change == "unrelated":
            assert response.status_code == 200
            current = fx.latest(game)
            assert current[field][name]["description"] not in ("", name)
            assert current["round_history"] == saved["round_history"]
            assert "新书" in current["items"]
        else:
            assert response.status_code == 409
            assert fx.latest(game) == saved and player.to_dict() == original


async def test_manual_save_point_survives_pruning_but_cannot_prove_a_continuous_target(slow_models):
    started, release, _ = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        anchor = get_game_db().create_save_point(game, user, player)
        assert anchor is not None
        saved = fx.latest(game)
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, ITEM))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                fx.save(game, {**saved, "items": {}})
                repo = StateRepository()
                with SessionLocal.begin() as db:
                    for _ in range(max(1, repo.AUTO_SNAPSHOT_KEEP_COUNT)):
                        db.add(GameState(game_id=game, week=0, age=27, state_json=saved))
                with SessionLocal() as db:
                    repo._prune_old_auto_snapshots(db, game)
                    assert db.get(GameState, anchor) is not None
            finally:
                release.set()
                response = await pending
        assert response.status_code == 409
        assert fx.latest(game) == saved and player.items == saved["items"]
