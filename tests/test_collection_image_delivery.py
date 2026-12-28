"""Real collection routes and SQLite. Only the external image model is replaced."""

import threading
import time
from uuid import uuid4

import pytest

from src.ai.image_client import ImageClient
from src.api.deps import get_current_user_optional
from src.api.routers import collection
from src.database.models import CollectionImageJob, Game, GameState, Image, SessionLocal
from src.services.collection_service import CollectionService, EntityNotFoundError
from src.services.image_service import get_image_thread_pool
from tests.collection_panel import image_bytes
from tests.collection_panel import panel as panel


def wait_result(client, base, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"{base}/image-jobs/{job_id}")
        assert response.status_code == 200, response.text
        result = response.json()
        if result["status"] not in ("running", "queued"):
            return result
        time.sleep(0.025)
    pytest.fail("collection image job did not finish")


def test_portrait_does_not_block_delete_or_run_twice(panel, monkeypatch):
    client, base, _, game_id = panel
    started, release = threading.Event(), threading.Event()
    renders = []

    def slow_provider(self, **request):
        renders.append(request["name"])
        started.set()
        assert release.wait(4), "the HTTP response waited for the provider"
        return [(image_bytes(), "portrait")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", slow_provider)
    path = f"{base}/characters/小林/generate-image"
    headers = {"Prefer": "respond-async", "X-Operation-ID": uuid4().hex}
    try:
        accepted = client.post(path, headers=headers)
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["data"]["job_id"]
        assert started.wait(2)
        duplicate = client.post(path, headers={"Prefer": "respond-async"})
        assert duplicate.json()["data"]["job_id"] == job_id
        assert client.delete(f"{base}/characters/小王").status_code == 200
        details = client.get(f"{base}/details").json()
        assert [c["name"] for c in details["characters"]] == ["主角", "小林"]
        assert details["pending_images"][0]["job_id"] == job_id
    finally:
        release.set()

    result = wait_result(client, base, job_id)
    assert result["status"] == "succeeded", result
    assert client.post(path, headers=headers).json()["data"]["job_id"] == job_id
    assert renders == ["小林"]
    refreshed = client.get(f"{base}/details").json()
    assert not refreshed["pending_images"]
    assert refreshed["characters"][1]["image_url"].startswith("/api/images/file/")
    with SessionLocal() as db:
        saved = (
            db.query(GameState)
            .filter_by(game_id=game_id)
            .order_by(GameState.state_id.desc())
            .first()
        )
        assert "小王" not in saved.state_json["characters"]
        assert db.query(Image).filter_by(game_id=game_id, is_active=True).count() == 1


def test_landmark_uses_real_location_image_and_removes_both_historical_types(panel):
    client, base, _, game_id = panel
    with SessionLocal() as db:
        for image_type in ("landmark", "location", "item"):
            db.add(
                Image(
                    game_id=game_id,
                    image_type=image_type,
                    entity_name="旧桥",
                    prompt_text="bridge",
                    storage_path=f"{game_id}/{image_type}/bridge.jpg",
                )
            )
        db.commit()
    details = client.get(f"{base}/details").json()
    assert details["landmarks"][0]["image_url"].endswith("/location/bridge.jpg")
    assert client.delete(f"{base}/landmarks/旧桥").status_code == 200
    with SessionLocal() as db:
        rows = db.query(Image).filter_by(game_id=game_id).all()
        assert [row.image_type for row in rows] == ["item"]


def test_only_visible_character_can_generate_and_redraw_uses_its_own_image(panel):
    _, _, state, game_id = panel
    state.character_settings = {"relationships": [{"name": "旧友", "relationship": "师姐"}]}
    with SessionLocal() as db:
        service = CollectionService(db)
        assert service.get_character_info_for_image("旧友", state).description == "师姐"
        service.validate_character_for_regenerate("旧友", state)
        assert "画师" in service.get_character_info_for_image("小林", state).description
        old = Image(
            game_id=game_id,
            image_type="character",
            entity_name="小王",
            prompt_text="portrait",
            storage_path="missing.jpg",
        )
        db.add(old)
        db.commit()
        with pytest.raises(EntityNotFoundError):
            service.regenerate_character_image(game_id, "小林", "长发", old.image_id)
        with pytest.raises(EntityNotFoundError):
            service.generate_character_image(game_id, "已删除", state)


@pytest.mark.parametrize(
    ("plural", "name", "provider"),
    [
        ("characters", "小林", "generate_character_images"),
        ("items", "铜镜", "generate_item_image"),
        ("landmarks", "旧桥", "generate_location_image"),
    ],
)
def test_slow_result_cannot_reattach_after_delete_and_recreate(
    panel, monkeypatch, plural, name, provider
):
    client, base, _, game_id = panel
    started, release = threading.Event(), threading.Event()

    futures = []
    pool = get_image_thread_pool()
    submit = pool.submit

    def track(*args, **kwargs):
        future = submit(*args, **kwargs)
        futures.append(future)
        return future

    monkeypatch.setattr(pool, "submit", track)
    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})

    def slow_provider(self, **kwargs):
        started.set()
        assert release.wait(4)
        if plural == "characters":
            return [(image_bytes(), "delayed")], None
        return image_bytes(), "delayed"

    monkeypatch.setattr(ImageClient, provider, slow_provider)
    try:
        response = client.post(
            f"{base}/{plural}/{name}/generate-image", headers={"Prefer": "respond-async"}
        )
        assert response.status_code == 202
        job_id = response.json()["data"]["job_id"]
        assert started.wait(2)
        assert client.delete(f"{base}/{plural}/{name}").status_code == 200
        assert client.post(f"{base}/{plural}/create", json={"name": name}).status_code == 200
    finally:
        release.set()

    futures[0].result(timeout=5)
    assert wait_result(client, base, job_id)["status"] == "cancelled"
    rows = client.get(f"{base}/details").json()[plural]
    assert next(row for row in rows if row["name"] == name)["image_generated"] is False
    with SessionLocal() as db:
        assert not db.query(Image).filter_by(game_id=game_id, is_active=True).count()


@pytest.mark.parametrize("path", ["items/铜镜", "landmarks/旧桥"])
def test_edit_during_image_job_does_not_overwrite_the_live_save(panel, monkeypatch, path):
    client, base, state, game_id = panel
    plural, name = path.split("/")
    monkeypatch.setattr(
        ImageClient, "generate_item_image", lambda *a, **kw: (image_bytes(), "mirror")
    )
    monkeypatch.setattr(
        ImageClient, "generate_location_image", lambda *a, **kw: (image_bytes(), "bridge")
    )
    response = client.post(f"{base}/{path}/generate-image", headers={"Prefer": "respond-async"})
    assert response.status_code == 202
    job_id = response.json()["data"]["job_id"]
    assert wait_result(client, base, job_id)["status"] == "succeeded"
    item = client.get(f"{base}/details").json()[plural][0]
    assert item["name"] == name and item["image_url"] and item["image_generated"]
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=game_id).count() == 0
    assert state.characters["小林"]["role"] == "画师"


def test_failed_recognition_save_rolls_back_all_categories(panel, monkeypatch):
    client, base, state, _ = panel
    monkeypatch.setattr(collection, "_save_player_state", lambda *args: False)
    data = {
        "items": [{"name": "旧信", "description": "描述"}],
        "characters": [{"name": "周然", "description": "描述"}],
        "landmarks": [{"name": "邮局", "description": "描述"}],
    }
    response = client.post(f"{base}/add-entities", json=data)
    assert response.status_code == 500, response.text
    assert set(state.items) == {"铜镜"} and set(state.landmarks) == {"旧桥"}
    assert set(state.characters) == {"小林", "小王"} and "周然" not in state.relationships


@pytest.mark.parametrize(
    "path,service,method",
    [
        ("items/铜镜", collection.ItemExtractionService, "generate_item_description"),
        ("landmarks/旧桥", collection.LandmarkExtractionService, "generate_landmark_description"),
    ],
)
def test_description_save_failure_restores_state(panel, monkeypatch, path, service, method):
    client, base, state, _ = panel
    plural, name = path.split("/")
    monkeypatch.setattr(service, method, lambda *a, **kw: "新描述")
    monkeypatch.setattr(collection, "_save_player_state", lambda *args: False)
    response = client.post(f"{base}/{path}/generate-description")
    assert response.status_code == 500
    assert "已恢复" in response.json()["detail"]
    assert getattr(state, plural)[name] == {"name": name}


def test_slow_description_cannot_block_delete_or_overwrite_recreated_item(panel, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    client, base, state, _ = panel
    started, release = threading.Event(), threading.Event()

    def slow_description(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return "旧描述"

    monkeypatch.setattr(
        collection.ItemExtractionService, "generate_item_description", slow_description
    )
    with ThreadPoolExecutor(max_workers=1) as caller:
        pending = caller.submit(client.post, f"{base}/items/铜镜/generate-description")
        try:
            assert started.wait(2)
            assert client.delete(f"{base}/items/铜镜").status_code == 200
            assert client.post(f"{base}/items/create", json={"name": "铜镜"}).status_code == 200
        finally:
            release.set()
        assert pending.result().status_code == 409
    assert not state.items["铜镜"]["description"]


def test_receipt_access_and_expiry(panel, monkeypatch):
    from datetime import datetime, timedelta

    client, base, _, game_id = panel
    monkeypatch.setattr(get_image_thread_pool(), "submit", lambda *a, **kw: None)
    post = client.post(f"{base}/items/铜镜/generate-image", headers={"Prefer": "respond-async"})
    job_id = post.json()["data"]["job_id"]
    url = f"{base}/image-jobs/{job_id}"
    with SessionLocal() as db:
        owner = db.get(Game, game_id).user_id
        db.get(CollectionImageJob, job_id).updated_at = datetime.utcnow() - timedelta(minutes=16)
        db.commit()
    client.app.dependency_overrides[get_current_user_optional] = lambda: owner + 1
    assert client.get(url).status_code == 404
    client.app.dependency_overrides[get_current_user_optional] = lambda: owner
    expired = client.get(url)
    assert expired.headers["cache-control"] == "no-store"
    assert expired.json()["error_code"] == "interrupted"
    assert not client.get(f"{base}/details").json()["pending_images"]
    again = client.post(f"{base}/items/铜镜/generate-image", headers={"Prefer": "respond-async"})
    assert again.json()["data"]["job_id"] != job_id


@pytest.mark.asyncio
async def test_literal_percent_in_name_is_not_decoded_twice(panel):
    import httpx

    client, base, state, _ = panel
    state.items["A"] = {"name": "A"}
    state.items["%41"] = {"name": "%41"}
    # Starlette TestClient unquotes an already-decoded URL path a second time.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
    ) as browser:
        assert (await browser.delete(f"{base}/items/%2541")).status_code == 200
    assert "A" in state.items and "%41" not in state.items


def test_failed_redraw_keeps_the_original_and_reports_safe_provider_reason(panel, monkeypatch):
    from src.ai.image_exceptions import ImageProviderError

    client, base, _, game_id = panel
    headers = {"Prefer": "respond-async"}
    monkeypatch.setattr(
        ImageClient, "generate_item_image", lambda *a, **kw: (image_bytes(), "mirror")
    )
    request = client.post(f"{base}/items/铜镜/generate-image", headers=headers)
    old = wait_result(client, base, request.json()["data"]["job_id"])["image_id"]

    def reject(self, **kwargs):
        raise ImageProviderError(
            code="minimax_2056",
            category="capacity",
            retryable=False,
            public_message="图片生成额度暂时不可用，请稍后再试",
        )

    monkeypatch.setattr(ImageClient, "edit_image", reject)
    redraw = f"{base}/items/铜镜/regenerate-image"
    request = client.post(redraw, headers=headers, json={"feedback": "改为银色"})
    failed = wait_result(client, base, request.json()["data"]["job_id"])
    assert failed["status"] == "failed" and failed["error_code"] == "minimax_2056"
    assert "额度" in failed["error_message"]
    with SessionLocal() as db:
        assert db.get(Image, old).is_active
    monkeypatch.setattr(ImageClient, "edit_image", lambda *a, **kw: [(image_bytes(), "new")])
    request = client.post(redraw, headers=headers, json={"feedback": "改为银色"})
    result = wait_result(client, base, request.json()["data"]["job_id"])
    assert result["status"] == "succeeded"
    with SessionLocal() as db:
        new = db.query(Image).filter_by(game_id=game_id, is_active=True).one()
        assert new.image_id == result["image_id"] and new.image_id != old


@pytest.mark.parametrize(
    "kind, name", [("characters", "小林"), ("items", "铜镜"), ("landmarks", "旧桥")]
)
def test_manual_deletion_survives_auto_recognition_but_allows_deliberate_add(panel, kind, name):
    from src.game.daily_enrichment import apply_daily_enrichment
    from src.game.state import PlayerState

    client, base, _, game_id = panel
    assert client.delete(f"{base}/{kind}/{name}").status_code == 200
    entities = {kind: [{"name": name, "description": "旧章节中的描述"}]}
    with SessionLocal() as db:
        saved = (
            db.query(GameState)
            .filter_by(game_id=game_id)
            .order_by(GameState.state_id.desc())
            .first()
        )
        restored = PlayerState.from_dict(saved.state_json)
    record = {"event_id": "next", "day_index": 10}
    apply_daily_enrichment(restored, record, {}, {}, entities)
    assert record["postprocessing"]["entities_materialized"][f"added_{kind}"] == []
    assert name not in getattr(restored, kind)

    ignored = client.post(f"{base}/add-entities", json={**entities, "automatic": True})
    assert ignored.json()[f"added_{kind}"] == []
    explicit = client.post(f"{base}/add-entities", json=entities)
    assert explicit.json()[f"added_{kind}"] == [name]
    assert any(entry["name"] == name for entry in client.get(f"{base}/details").json()[kind])


def test_old_weekly_enrichment_cannot_restore_deleted_items(panel):
    from src.api.services.weekly_enrichment import _merge_results

    client, base, state, _ = panel
    assert client.delete(f"{base}/items/铜镜").status_code == 200
    assert client.delete(f"{base}/landmarks/旧桥").status_code == 200
    before = state.model_copy(deep=True)
    worker = before.model_copy(deep=True)
    worker.items.update({"铜镜": {"name": "铜镜"}, "新信": {"name": "新信"}})
    worker.landmarks["旧桥"] = {"name": "旧桥"}
    assert _merge_results(before, worker, state)
    assert "新信" in state.items and "铜镜" not in state.items
    assert "旧桥" not in state.landmarks


def test_readd_after_later_choice_recovers_affinity_without_an_invisible_duplicate(panel):
    client, base, state, _ = panel
    assert client.delete(f"{base}/characters/小林").status_code == 200
    state.relationships["小林"] = 68
    response = client.post(f"{base}/characters/create", json={"name": "小林"})
    assert response.status_code == 200
    assert state.characters["小林"]["affinity"] == 68
    assert not state.collection_exclusions


def test_failed_delete_rolls_back_the_auto_recognition_exclusion(panel, monkeypatch):
    client, base, state, _ = panel
    monkeypatch.setattr(collection, "_save_player_state", lambda *args: False)
    assert client.delete(f"{base}/characters/小林").status_code == 500
    assert "小林" in state.characters
    assert not state.collection_exclusions


def test_late_image_never_publishes_across_a_rewind(panel, monkeypatch):
    client, base, state, game_id = panel
    started, release = threading.Event(), threading.Event()

    def provider(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return image_bytes(), "former save"

    monkeypatch.setattr(ImageClient, "generate_item_image", provider)
    try:
        job = client.post(f"{base}/items/铜镜/generate-image", headers={"Prefer": "respond-async"})
        assert started.wait(2)
        state.save_branch = uuid4().hex
        with SessionLocal() as db:
            db.add(
                GameState(
                    game_id=game_id, week=state.week, age=state.age, state_json=state.to_dict()
                )
            )
            db.commit()
    finally:
        release.set()
    result = wait_result(client, base, job.json()["data"]["job_id"])
    assert result["status"] == "cancelled"
    assert not client.get(f"{base}/details").json()["items"][0]["image_generated"]


def test_portrait_and_feedback_share_the_current_story_and_npc(panel, monkeypatch):
    client, base, state, _ = panel
    state.character_settings = {
        "story_origin": {"start_date": "0698-01-01", "era_description": "唐代"},
        "era": {"era_name": "旧设定"},
    }
    state.characters["小林"]["occupation"] = "宫廷画工"
    renders = []

    def capture(self, **request):
        renders.append(request)
        return [(image_bytes(), "portrait")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", capture)
    path = f"{base}/characters/小林"
    first = client.post(f"{path}/generate-image")
    assert first.status_code == 200, first.text
    redraw = client.post(f"{path}/regenerate-image", json={"feedback": "戴帽子"})
    assert redraw.status_code == 200, redraw.text
    assert len(renders) == 2
    for request in renders:
        assert "唐代" in request["era"] and "698年" in request["era"]
        assert "画师" in request["description"] and "宫廷画工" in request["description"]
    assert renders[1]["feedback"] == "戴帽子"
    assert renders[1]["reference_image_url"]


def test_saved_deletion_blocks_late_image_even_when_cleanup_is_unavailable(panel, monkeypatch):
    client, base, _, game_id = panel
    started, release = threading.Event(), threading.Event()

    def fail_cleanup(*args, **kwargs):
        raise OSError("transient cleanup error")

    def slow_provider(self, **request):
        started.set()
        assert release.wait(4)
        return image_bytes(), "bridge"

    monkeypatch.setattr(CollectionService, "_delete_entity_image_records", fail_cleanup)
    monkeypatch.setattr(ImageClient, "generate_location_image", slow_provider)
    path = f"{base}/landmarks/旧桥"
    try:
        job = client.post(f"{path}/generate-image", headers={"Prefer": "respond-async"})
        job_id = job.json()["data"]["job_id"]
        assert started.wait(2)
        assert client.delete(path).status_code == 200
    finally:
        release.set()
    assert wait_result(client, base, job_id)["status"] == "cancelled"
    with SessionLocal() as db:
        assert not db.query(Image).filter_by(game_id=game_id).count()


@pytest.mark.parametrize("change_selection", [False, True])
def test_collection_redraw_uses_only_the_selected_portrait_slot(
    panel, monkeypatch, change_selection
):
    import base64

    from src.database.models import (
        PortraitCandidateBatch,
        PortraitCandidateSlot,
        PortraitImageGenerationJob,
        PortraitSelection,
    )
    from src.services.image_storage import ImageStorageService

    client, base, _, game_id = panel
    with SessionLocal() as db:
        owner = db.get(Game, game_id).user_id
        job = PortraitImageGenerationJob(
            game_id=game_id, user_id=owner, request_json={}, status="succeeded"
        )
        db.add(job)
        db.flush()
        batch = PortraitCandidateBatch(
            game_id=game_id, user_id=owner, job_id=job.job_id, mode="initial"
        )
        db.add(batch)
        db.flush()
        batch_id = batch.batch_id
        ids = []
        for i in range(2):
            path, storage = ImageStorageService().save_image(
                image_bytes() if i == 0 else b"sibling", game_id, "character", f"variant-{i}"
            )
            if i == 0:
                reference = ImageStorageService().get_image_data(path, storage)
            portrait = Image(
                game_id=game_id,
                image_type="character",
                entity_name="主角",
                entity_key="player_main",
                storage_path=path,
                storage_type=storage,
                is_primary=i == 1,
                is_active=True,
                prompt_text="candidate",
                metadata_json={"batch_id": batch_id, "slot_index": i},
            )
            db.add(portrait)
            db.flush()
            ids.append(portrait.image_id)
            db.add(
                PortraitCandidateSlot(
                    batch_id=batch_id, slot_index=i, image_id=portrait.image_id, status="ready"
                )
            )
        db.add(PortraitSelection(game_id=game_id, image_id=ids[0], is_user_selected=True))
        db.commit()

    assert "variant-0" in client.get(f"{base}/details").json()["characters"][0]["image_url"]
    refs = []

    def redraw(self, **request):
        refs.append(base64.b64decode(request["reference_image_url"].split(",")[1]))
        if change_selection:
            with SessionLocal() as db:
                db.get(PortraitSelection, game_id).image_id = ids[1]
                db.commit()
        return [(image_bytes(), "new")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", redraw)
    response = client.post(f"{base}/characters/主角/regenerate-image", json={"feedback": "束发"})
    assert reference and refs == [reference]
    assert response.status_code == (409 if change_selection else 200), response.text
    with SessionLocal() as db:
        current = db.get(PortraitSelection, game_id)
        slot0 = ids[0] if change_selection else response.json()["data"]["image_id"]
        assert current.is_user_selected
        assert current.image_id == (ids[1] if change_selection else slot0)
        assert db.get(PortraitCandidateSlot, (batch_id, 0)).image_id == slot0
        assert db.get(PortraitCandidateSlot, (batch_id, 1)).image_id == ids[1]
        assert {
            img.image_id for img in db.query(Image).filter_by(game_id=game_id, is_active=True)
        } == {slot0, ids[1]}
        assert db.get(Image, ids[0]).is_active == change_selection


def test_replaced_source_is_never_used_as_feedback_reference(panel, monkeypatch):
    from src.services.image_service import ImageService

    client, base, _, _ = panel
    renders = []

    def capture(self, **request):
        renders.append(request["name"])
        return [(image_bytes(), "portrait")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", capture)
    path = f"{base}/characters/小林"
    source_id = client.post(f"{path}/generate-image").json()["data"]["image_id"]
    redraw = ImageService.regenerate_image

    def replace_after_lookup(self, **request):
        with SessionLocal() as db:
            source = db.get(Image, source_id)
            source.version += 1
            db.commit()
        return redraw(self, **request)

    monkeypatch.setattr(ImageService, "regenerate_image", replace_after_lookup)
    response = client.post(f"{path}/regenerate-image", json={"feedback": "改发型"})
    assert response.status_code == 409
    assert renders == ["小林"]


def test_old_client_retry_waits_for_the_existing_job_without_holding_a_lock(panel, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    client, base, _, _ = panel
    started, observed, release = threading.Event(), threading.Event(), threading.Event()
    renders = []
    read = collection.image_status

    def slow_provider(*args, **kwargs):
        renders.append("mirror")
        started.set()
        assert release.wait(5)
        return image_bytes(), "mirror"

    def observe_read(*args, **kwargs):
        receipt = read(*args, **kwargs)
        if receipt.status == "running":
            observed.set()
        return receipt

    monkeypatch.setattr(ImageClient, "generate_item_image", slow_provider)
    monkeypatch.setattr(collection, "image_status", observe_read)
    path = f"{base}/items/铜镜/generate-image"
    with ThreadPoolExecutor(max_workers=1) as callers:
        try:
            accepted = client.post(path, headers={"Prefer": "respond-async"})
            job_id = accepted.json()["data"]["job_id"]
            assert started.wait(2)
            # A cached client doesn't send Prefer and has no receipt polling UI.
            waiting = callers.submit(client.post, path)
            assert observed.wait(2)
            assert client.delete(f"{base}/characters/小王").status_code == 200
        finally:
            release.set()
        response = waiting.result(timeout=4)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["image_id"] == wait_result(client, base, job_id)["image_id"]
    assert renders == ["mirror"]


@pytest.mark.parametrize("use_origin_commit", [True, False])
def test_first_collection_portrait_cannot_cross_a_story_origin_change(
    panel, monkeypatch, use_origin_commit
):
    from concurrent.futures import ThreadPoolExecutor

    from src.database.state_repository import StateRepository
    from src.game.state import PlayerState
    from src.game.story_origin import rebase_draft_story_origin

    client, base, state, game_id = panel
    started, release = threading.Event(), threading.Event()
    old = {
        "revision": 1,
        "start_date": "0960-01-01",
        "starting_age": 20,
        "era_description": "北宋初年的州城",
        "life_stage_description": "初入成年的人生阶段",
        "world_context": "驿路与坊市连接地方社会",
    }
    state.character_settings = {"story_origin": old}
    with SessionLocal() as db:
        game = db.get(Game, game_id)
        game.initial_state = state.to_dict()
        user_id = game.user_id
        db.commit()
    new = PlayerState.from_dict(
        rebase_draft_story_origin(
            state.to_dict(),
            dict(
                old,
                start_date="2026-05-01",
                era_description="现代都市",
                world_context="科技蓬勃发展的现代城市",
            ),
            expected_revision=1,
        )
    )
    assert new.save_branch == state.save_branch
    assert new.character_settings["story_origin"]["revision"] == 2

    def delayed(self, **request):
        started.set()
        assert release.wait(5)
        return [(image_bytes(), "former origin")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", delayed)
    path = f"{base}/characters/主角/generate-image"
    op = uuid4().hex
    with ThreadPoolExecutor(max_workers=1) as callers:
        try:
            waiting = callers.submit(client.post, path, headers={"X-Operation-ID": op})
            assert started.wait(2)
            with SessionLocal() as db:
                if use_origin_commit:
                    StateRepository.save_story_origin_progress_in_session(
                        db, game_id, user_id, new, expected_revision=1
                    )
                    assert db.get(CollectionImageJob, op).active_key is None
                else:
                    db.add(
                        GameState(game_id=game_id, week=0, age=new.age, state_json=new.to_dict())
                    )
                    db.commit()
        finally:
            release.set()
        response = waiting.result(timeout=5)
    assert response.status_code == 409
    assert wait_result(client, base, op)["status"] == "cancelled"
    # A stale tab must not launch another old-origin job after the change.
    assert client.post(path, headers={"Prefer": "respond-async"}).status_code == 409
    with SessionLocal() as db:
        assert not db.query(Image).filter_by(game_id=game_id).count()
    assert not client.get(f"{base}/details").json()["pending_images"]


@pytest.mark.parametrize("restore_snapshot", [True, False])
def test_restored_branch_can_render_same_name_before_old_render_finishes(
    panel, monkeypatch, restore_snapshot
):
    from concurrent.futures import ThreadPoolExecutor

    from src.database.save_point_repository import SavePointRepository
    from src.database.state_repository import StateRepository

    client, base, state, game_id = panel
    with SessionLocal() as db:
        owner = db.get(Game, game_id).user_id
    points = SavePointRepository()
    point = points.create_save_point(game_id, owner, state)
    source, _ = points.select_save_point(point, owner)
    started, release = threading.Event(), threading.Event()
    renders = []

    def provider(self, **request):
        renders.append(request["name"])
        if len(renders) == 1:
            started.set()
            assert release.wait(8)
            return [(image_bytes(), "old")], None
        return [(image_bytes(), "new")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", provider)
    path = f"{base}/characters/小林/generate-image"
    first, second = uuid4().hex, uuid4().hex
    with ThreadPoolExecutor(max_workers=1) as callers:
        try:
            prior = callers.submit(client.post, path, headers={"X-Operation-ID": first})
            assert started.wait(2)
            if restore_snapshot:
                assert StateRepository().save_game_progress(game_id, state, restore=source)
            else:
                # A new head can also become visible to another process without
                # the old in-memory render being interrupted.
                state.save_branch = uuid4().hex
                with SessionLocal() as db:
                    db.add(
                        GameState(
                            game_id=game_id,
                            week=state.week,
                            age=state.age,
                            state_json=state.to_dict(),
                        )
                    )
                    db.commit()
            assert state.save_branch
            pending = client.get(f"{base}/details").json()["pending_images"]
            current = client.post(
                path, headers={"Prefer": "respond-async", "X-Operation-ID": second}
            )
            assert current.status_code == 202, current.text
            assert current.json()["data"]["job_id"] == second
            assert not pending
            if restore_snapshot:
                assert wait_result(client, base, first)["status"] == "cancelled"
            assert (
                client.post(
                    path, headers={"Prefer": "respond-async", "X-Operation-ID": first}
                ).status_code
                == 409
            )
            assert wait_result(client, base, second)["status"] == "succeeded"
        finally:
            release.set()
        assert prior.result(timeout=4).status_code == 409
    assert renders == ["小林", "小林"]
    with SessionLocal() as db:
        assert db.query(Image).filter_by(game_id=game_id).one().prompt_text == "new"
        assert db.get(CollectionImageJob, first).status == "cancelled"
