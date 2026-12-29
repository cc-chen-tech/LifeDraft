"""The panel can explicitly generate again after a confirmed rewind."""

import pytest

from src.api.services.save_point_preview import confirm_preview, open_preview
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from tests import test_collection_image_receipts as receipts

slow_models = receipts.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("kind,name", [
    ("items", "木盒"), ("landmarks", "古桥"), ("characters", "友人"), ("characters", "陆明"),
])
async def test_current_branch_may_render_an_empty_restored_card_but_not_redraw_future_art(
    slow_models, kind, name,
):
    slow_models[1].set()
    with receipts.reader() as (game, user, auth):
        database = get_game_db()
        state = session_store.get(game, user).game_loop.get_state()
        point = database.create_save_point(game, user, state)
        assert point
        root = f"/api/collection/{game}"
        target = f"{root}/{kind}/{name}"
        async with receipts.asgi(auth) as client:
            async def image_url(suffix):
                result = await client.get(root + suffix)
                assert result.status_code == 200
                return next(row["image_url"] for row in result.json()[kind] if row["name"] == name)

            first = await client.post(target + "/generate-image")
            assert first.status_code == 200
            future_url = await image_url("")
            assert future_url
            preview = open_preview(point, user)
            try:
                assert confirm_preview(database, game, user, preview.preview.etag)
                assert (await client.post(target + "/generate-image")).status_code == 409
                client.headers["X-Story-Source-Branch"] = preview.game_loop.get_state().save_branch
                assert not await image_url("")
                assert not await image_url("/details")
                if kind != "landmarks":
                    redraw = await client.post(target + "/regenerate-image", json={"feedback": "青色"})
                    assert redraw.status_code == 409
                fresh = await client.post(target + "/generate-image")
                assert fresh.status_code == 200
                assert first.json()["data"]["image_id"] != fresh.json()["data"]["image_id"]
                current = await image_url("")
                assert current and current != future_url and current == await image_url("/details")
            finally:
                preview.game_loop.shutdown()
                preview.game_loop.ai_generator.ai_client.client.close()


@pytest.mark.parametrize("kind,name,card", [
    ("items", "木盒", "item"), ("landmarks", "古桥", "landmark"),
    ("characters", "陆明", "player"), ("characters", "友人", "character"),
])
async def test_new_art_after_unknown_rewind_replaces_only_the_explicit_card(
    slow_models, kind, name, card,
):
    from src.database.models import GameState, PortraitSelection, SessionLocal
    from src.database.save_point_repository import SavePointRepository

    started, release, _ = slow_models
    release.set()
    with receipts.reader() as (game, user, auth):
        database = get_game_db()
        state = session_store.get(game, user).game_loop.get_state()
        point = database.create_save_point(game, user, state)
        assert point
        root = f"/api/collection/{game}"
        target = f"{root}/{kind}/{name}"
        async with receipts.asgi(auth) as client:
            async def image_url(suffix):
                result = await client.get(root + suffix)
                assert result.status_code == 200
                return next(row["image_url"] for row in result.json()[kind] if row["name"] == name)

            first = await client.post(target + "/generate-image")
            assert first.status_code == 200
            previous = first.json()["data"]["image_id"]
            previous_url = await image_url("")
            assert previous_url
            with SessionLocal.begin() as db:
                db.get(GameState, point).collection_images = None
                if card == "player":
                    db.merge(PortraitSelection(game_id=game, image_id=previous, is_user_selected=True))
            preview = open_preview(point, user)
            try:
                assert confirm_preview(database, game, user, preview.preview.etag)
                current = preview.game_loop.get_state()
                client.headers["X-Story-Source-Branch"] = current.save_branch
                assert not await image_url("")
                assert not await image_url("/details")
                started.clear()
                if kind != "landmarks":
                    redraw = await client.post(target + "/regenerate-image", json={"feedback": "青色"})
                    assert redraw.status_code == 409 and not started.is_set()
                fresh = await client.post(target + "/generate-image")
                assert fresh.status_code == 200
                new = fresh.json()["data"]["image_id"]
                assert new != previous
                current_url = await image_url("")
                assert current_url and current_url != previous_url and current_url == await image_url("/details")
                started.clear()
                again = await client.post(target + "/generate-image")
                assert again.status_code == 200 and again.json()["data"]["image_id"] == new
                assert not started.is_set()
                saved = database.create_save_point(game, user, current)
                assert saved
                source, _ = SavePointRepository().select_save_point(saved, user)
                assert [(ref.kind, ref.image_id) for ref in source.images] == [(card, new)]
                assert source.knows_collection_card(card, name)
                assert not source.knows_collection_card("item", "另一物品")
                assert await image_url("") == current_url == await image_url("/details")
                if card == "player":
                    portrait = await client.get(f"/api/images/character/selection?game_id={game}")
                    assert portrait.status_code == 200 and portrait.json() == {"game_id": game, "image_id": new}
                    gallery = await client.get(f"/api/images/game/{game}?image_type=character")
                    assert gallery.status_code == 200 and gallery.json()["total"] == 1
                    assert gallery.json()["images"][0]["image_id"] == new
            finally:
                preview.game_loop.shutdown()
                preview.game_loop.ai_generator.ai_client.client.close()
