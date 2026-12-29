"""A model result may replace its own field, never the latest chapter or a new owner."""

import asyncio

import pytest
from sqlalchemy import text

from src.api.session_store import session_store
from src.database.models import SessionLocal
from tests import collection_text_fixture as fx

slow_models = fx.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ITEM = "items/木盒/generate-description"
LANDMARK = "landmarks/古桥/generate-description"
CREATE = "items/create"


def start(client, game, action, **kwargs):
    data = {"name": "纸鸢", "generate_description": True} if action == CREATE else {}
    return client.post(f"/api/collection/{game}/{action}", json=data, **kwargs)


@pytest.mark.parametrize("action", [ITEM, LANDMARK, CREATE])
async def test_model_wait_releases_the_only_connection_and_preserves_a_newer_chapter(
    slow_models, action
):
    started, release, expired = slow_models
    with fx.reader() as (game, _, auth), fx.reader() as (other, _, viewer):
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, action))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                assert SessionLocal.kw["bind"].pool.checkedout() == 0
                assert (await client.get("/api/health")).status_code == 200
                assert (
                    await client.get(f"/api/collection/{other}/details", headers=viewer)
                ).status_code == 200
                newer = fx.latest(game)
                newer["round_history"].append({"event_description": "清晨启程。"})
                newer["items"]["新书"] = {"name": "新书"}
                newer["collection_exclusions"] = {"items": ["旧书"]}
                fx.save(game, newer)
            finally:
                release.set()
                result = await pending
        assert not expired.is_set() and result.status_code == 200
        updated = fx.latest(game)
        assert updated["round_history"] == newer["round_history"]
        assert updated["collection_exclusions"] == newer["collection_exclusions"]
        assert "新书" in updated["items"]
        field, name, _ = (action if action != CREATE else "items/纸鸢/new").split("/")
        assert updated[field][name]["description"] not in (name, "")


@pytest.mark.parametrize("action", [ITEM, LANDMARK, CREATE])
@pytest.mark.parametrize("change", ["branch", "entry", "retire"])
async def test_stale_description_is_never_published(slow_models, action, change):
    started, release, expired = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        before = player.to_dict()
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, action))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                newer = fx.latest(game)
                if change == "retire":
                    assert session_store.remove(game, user)
                else:
                    if change == "branch":
                        newer["save_branch"] = "a" * 32
                    else:
                        field, key, _ = (action if action != CREATE else "items/纸鸢/new").split(
                            "/"
                        )
                        newer[field][key] = {"name": key, "description": "新内容"}
                    fx.save(game, newer)
            finally:
                release.set()
                result = await pending
        assert result.status_code == 409 and not expired.is_set()
        assert fx.latest(game) == newer and player.to_dict() == before


@pytest.mark.parametrize("advance", ["saved", "live"])
async def test_new_item_cannot_be_backdated(slow_models, advance):
    started, release, _ = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        async with fx.asgi(auth) as client:
            pending = asyncio.create_task(start(client, game, CREATE))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                if advance == "saved":
                    fx.save(game, {**fx.latest(game), "week": 1})
                else:
                    player.week += 1
            finally:
                release.set()
                response = await pending
        assert response.status_code == 409
        assert "纸鸢" not in fx.latest(game)["items"] and "纸鸢" not in player.items


@pytest.mark.parametrize("field", ["items", "landmarks"])
@pytest.mark.parametrize("exists", [True, False])
async def test_description_uses_the_exact_path_key(slow_models, field, exists):
    started, release, _ = slow_models
    release.set()
    with fx.reader() as (game, user, auth):
        record = {"林 远": {"name": "林 远", "description": "原记"}}
        if exists:
            record["林%20远"] = {"name": "林%20远", "description": "同名"}
        setattr(session_store.get(game, user).game_loop.get_state(), field, record)
        fx.save(game, {**fx.latest(game), field: record})
        async with fx.asgi(auth) as client:
            response = await start(client, game, field + "/林%2520远/generate-description")
        assert response.status_code == (200 if exists else 404) and started.is_set() == exists
        saved = fx.latest(game)[field]
        assert saved["林 远"]["description"] == "原记"
        if exists:
            assert saved["林%20远"]["description"] != "同名"


@pytest.mark.parametrize("action", [ITEM, LANDMARK, CREATE])
async def test_description_storage_failure_preserves_original_and_allows_retry(slow_models, action):
    slow_models[1].set()
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        before = player.to_dict()
        saved = fx.latest(game)
        with SessionLocal.begin() as db:
            db.execute(
                text(
                    "CREATE TRIGGER refuse AFTER INSERT ON game_states BEGIN SELECT RAISE(ABORT,'busy'); END"
                )
            )
        async with fx.asgi(auth) as client:
            response = await start(client, game, action)
            assert response.status_code == 500 and "已恢复" in response.json()["detail"]
            assert before == player.to_dict() and saved == fx.latest(game)
            with SessionLocal.begin() as db:
                db.execute(text("DROP TRIGGER refuse"))
            assert (await start(client, game, action)).status_code == 200


@pytest.mark.parametrize("source", ["request", "save", "entry", "duplicate"])
async def test_refuse_invalid_sources_and_duplicates_before_spending_model_calls(
    slow_models, source
):
    started, release, _ = slow_models
    with fx.reader() as (game, user, auth):
        async with fx.asgi(auth) as client:
            pending = None
            headers = {}
            if source == "duplicate":
                pending = asyncio.create_task(start(client, game, ITEM))
                assert await asyncio.to_thread(started.wait, 5)
            else:
                release.set()
                if source == "request":
                    headers = {"X-Story-Source-Branch": "b" * 32}
                else:
                    saved = fx.latest(game)
                    if source == "save":
                        saved["save_branch"] = "b" * 32
                    else:
                        saved["items"]["木盒"]["description"] = "新记"
                    fx.save(game, saved)
            try:
                response = await start(client, game, ITEM, headers=headers)
            finally:
                if pending:
                    release.set()
                    await pending
            assert response.status_code == 409
            assert started.is_set() == bool(pending)


async def test_description_cannot_attach_after_delete_and_identical_recreation(slow_models):
    started, release, _ = slow_models
    with fx.reader() as (game, user, auth):
        player = session_store.get(game, user).game_loop.get_state()
        async with fx.asgi(auth) as client:
            payload = {"items": [{"name": "信封", "description": "纸质"}]}
            base = f"/api/collection/{game}"
            assert (await client.post(base + "/add-entities", json=payload)).status_code == 200
            original = player.items["信封"]
            action = asyncio.create_task(start(client, game, "items/信封/generate-description"))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                assert (await client.delete(base + "/items/信封")).status_code == 200
                assert (await client.post(base + "/add-entities", json=payload)).status_code == 200
                assert original == player.items["信封"] and original is not player.items["信封"]
            finally:
                release.set()
                result = await action
        assert result.status_code == 409
        assert fx.latest(game)["items"]["信封"] == original
