"""A collection landmark never adopts or removes a separate gallery location."""

import asyncio

import pytest

from src.api.session_store import session_store
from src.database.models import CollectionImageJob, Image, SessionLocal
from src.database.singletons import get_game_db
from src.services.collection_image_jobs import ImageCommand
from src.services.collection_service import CollectionService
from src.services.image import ImageService as ImageFacade
from src.services.image.ownership import StoredImage
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as fx

slow_models = fx.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
NAME = "古桥"
LANDMARK = "landmark_古桥"
LOCATION = "location_古桥"
OWNED = [("landmark", None), ("landmark", ""), ("landmark", LANDMARK), ("location", LANDMARK)]


def seed(game, kind, key):
    image_id = fx.seed_image(game, kind, NAME)
    with SessionLocal.begin() as db:
        image = db.get(Image, image_id)
        image.entity_key = key
        return image_id, ImageStorageService().get_full_path(image.storage_path)


async def card(client, base):
    cards = []
    for suffix in ("", "/details"):
        response = await client.get(base + suffix)
        assert response.status_code == 200
        cards.append(response.json()["landmarks"][0])
    assert cards[0] == cards[1]
    return cards[0]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_only_a_collection_image_can_satisfy_a_landmark_request(slow_models, asynchronous):
    started, release, _ = slow_models
    release.set()
    with fx.reader() as (game, user, auth):
        base = f"/api/collection/{game}"
        endpoint = base + "/landmarks/古桥"
        async with fx.asgi(auth) as client:
            # Even the old saved flag cannot prove that a standalone scene is the landmark.
            if asynchronous:
                player = session_store.get(game, user).game_loop.get_state()
                player.update_landmark(NAME, image_generated=True)
                assert get_game_db().save_game_progress(game, player)
            ordinary = await client.post(
                "/api/images/generate",
                json={
                    "game_id": game,
                    "image_type": "location",
                    "entity_name": NAME,
                    "description": "远景",
                },
            )
            assert ordinary.status_code == 200
            location = ordinary.json()["images"][0]
            assert location["entity_key"] == LOCATION
            independent = location["image_id"]
            with SessionLocal() as db:
                original = ImageStorageService().get_full_path(
                    db.get(Image, independent).storage_path
                )
            original_data = original.read_bytes()
            started.clear()
            before = await card(client, base)
            headers = fx.headers() if asynchronous else {}
            response = await client.post(endpoint + "/generate-image", headers=headers)
            assert response.status_code == (202 if asynchronous else 200)
            data = response.json()["data"]
            if asynchronous:
                data = await fx.result(client, base, data["job_id"])
                assert data["status"] == "succeeded"
            owned = data["image_id"]
            after = await card(client, base)
            with SessionLocal() as db:
                image = db.get(Image, owned)
                dedicated = image.entity_key
                local = ImageStorageService().get_full_path(image.storage_path)
                expected = ImageService(db).get_image_url(image)
            assert (await client.delete(endpoint)).status_code == 200
            with SessionLocal() as db:
                assert db.get(Image, independent) and original.read_bytes() == original_data
                assert db.get(Image, owned) is None and not local.exists()
            assert started.is_set() and independent != owned and dedicated == LANDMARK
            assert before["image_url"] is None and not before["image_generated"]
            assert after["image_url"] == expected and after["image_generated"]
            assert (
                await client.post(base + "/landmarks/create", json={"name": NAME})
            ).status_code == 200
            assert not (await card(client, base))["image_generated"]


@pytest.mark.parametrize("kind,key", OWNED)
async def test_legacy_landmark_beats_a_newer_independent_location_and_is_the_only_deletion(
    slow_models, kind, key
):
    started, release, _ = slow_models
    release.set()
    with fx.reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        owned, path = seed(game, kind, key)
        standalone, file = seed(game, "location", LOCATION)
        async with fx.asgi(auth) as client:
            response = await client.post(
                base + "/landmarks/古桥/generate-image", headers=fx.headers()
            )
            assert response.status_code == 202
            complete = await fx.result(client, base, response.json()["data"]["job_id"])
            assert complete["image_id"] == owned and not started.is_set()
            detail = await card(client, base)
            with SessionLocal() as db:
                expected = ImageService(db).get_image_url(db.get(Image, owned))
                assert detail["image_url"] == expected
                assert CollectionService(db)._get_entity_image(game, "landmark", NAME) == (
                    expected,
                    True,
                )
                for service in (ImageService(db), ImageFacade(db)):
                    assert service.get_active_image(game, "landmark", NAME).image_id == owned
                    assert service.get_active_image(game, "location", NAME).image_id == standalone
            assert (await client.delete(base + "/landmarks/古桥")).status_code == 200
            with SessionLocal() as db:
                assert db.get(Image, standalone) and file.is_file()
                assert db.get(Image, owned) is None and not path.exists()


@pytest.mark.parametrize(
    "kind,key",
    [("location", None), ("location", ""), ("location", "landmark_别处"), ("landmark", LOCATION)],
)
async def test_uncertain_keys_never_grant_ownership(slow_models, kind, key):
    with fx.reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        protected, path = seed(game, kind, key)
        async with fx.asgi(auth) as client:
            entry = await card(client, base)
            assert (await client.delete(base + "/landmarks/古桥")).status_code == 200
        with SessionLocal() as db:
            assert db.get(Image, protected) and path.is_file()
        assert entry["image_url"] is None and not entry["image_generated"]


@pytest.mark.parametrize("kind,key", OWNED + [("location", LOCATION)])
async def test_publish_compares_only_the_landmark_source(slow_models, kind, key):
    started, release, expired = slow_models
    with fx.reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        async with fx.asgi(auth) as client:
            queued = await client.post(
                base + "/landmarks/古桥/generate-image", headers=fx.headers()
            )
            assert queued.status_code == 202
            try:
                assert await asyncio.to_thread(started.wait, 5)
                previous, original = seed(game, kind, key)
            finally:
                release.set()
                result = await fx.result(client, base, queued.json()["data"]["job_id"])
            assert not expired.is_set()
            independent = key == LOCATION
            assert result["status"] == ("succeeded" if independent else "cancelled")
            with SessionLocal() as db:
                rows = db.query(Image).filter_by(game_id=game).all()
                assert len(rows) == 1 + int(independent)
                assert db.get(Image, previous).is_active and original.is_file()
                if independent:
                    assert db.get(Image, result["image_id"]).entity_key == LANDMARK


async def test_stale_receipt_cannot_claim_a_location_even_if_its_fingerprint_matches(slow_models):
    with fx.reader() as (game, user, auth):
        image_id, _ = seed(game, "location", LOCATION)
        headers = fx.headers()
        job_id = headers["X-Operation-ID"]
        command = ImageCommand(game, user, "landmark", NAME)
        with SessionLocal.begin() as db:
            db.add(
                CollectionImageJob(
                    game_id=game,
                    user_id=user,
                    job_id=job_id,
                    entity_type="landmark",
                    name=NAME,
                    request_digest=command.digest(session_store.get(game, user).game_loop.get_state()),
                    status="succeeded",
                    redraw=False,
                    image_id=image_id,
                    result_fingerprint=StoredImage.capture(db.get(Image, image_id)).fingerprint(),
                )
            )
        base = f"/api/collection/{game}"
        async with fx.asgi(auth) as client:
            result = await fx.result(client, base, job_id)
            assert result["status"] == "cancelled" and result["image_id"] is None
            response = await client.post(
                base + "/landmarks/古桥/generate-image", headers={"X-Operation-ID": job_id}
            )
            assert response.status_code == 409 and not slow_models[0].is_set()


async def test_both_readers_choose_latest_landmark_and_keep_shared_location_file(slow_models):
    with fx.reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        old, old_file = seed(game, "landmark", None)
        latest, shared = seed(game, "location", LANDMARK)
        with SessionLocal.begin() as db:
            db.get(Image, old).version = 9
            ordinary = Image(
                game_id=game,
                image_type="location",
                entity_key=LOCATION,
                entity_name=NAME,
                prompt_text="gallery",
                storage_path=str(shared.resolve()),
            )
            db.add(ordinary)
            db.flush()
            separate = ordinary.image_id
            expected = ImageService(db).get_image_url(db.get(Image, latest))
        async with fx.asgi(auth) as client:
            assert (await card(client, base))["image_url"] == expected
            with SessionLocal() as db:
                for service in (ImageService(db), ImageFacade(db)):
                    assert service.get_active_image(game, "landmark", NAME).image_id == latest
            assert (await client.delete(base + "/landmarks/古桥")).status_code == 200
        with SessionLocal() as db:
            assert db.get(Image, old) is None and not old_file.exists()
            assert db.get(Image, latest) is None
            assert db.get(Image, separate) and shared.is_file()
