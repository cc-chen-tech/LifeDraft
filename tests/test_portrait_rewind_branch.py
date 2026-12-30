"""Durable portrait jobs may not cross a rewind with an identical origin revision."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event

from config.settings import settings
from scripts.model_smoke import _create_owned_fixture
from src.api.deps import create_token
from src.api.routers.images import get_character_portrait_job, get_latest_character_portrait_job
from src.database.models import (
    Image, PortraitCandidateBatch, PortraitCandidateSlot, PortraitImageGenerationJob, PortraitSelection, SessionLocal,
)
from src.database.save_point_repository import SavePointRepository
from src.game.state import PlayerState
from src.services.portrait_candidate_jobs import (
    candidate_batch_state, enqueue_candidate_batch, retry_candidate_batch,
)
from src.services.portrait_image_jobs import PortraitImageJobService, run_portrait_image_job
from src.services.portrait_selection import is_selectable_candidate, selected_portrait
from tests import test_collection_image_receipts as receipts
from tests.test_collection_snapshot_restore import confirm, picture

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration


def rewind(user, game, point):
    return confirm(game, user, point).save_branch


def enqueue(db, user, game, mode):
    if mode == "candidate":
        return enqueue_candidate_batch(db, user, game, "initial")
    return PortraitImageJobService(db).enqueue(user, {
        "game_id": game, "entity_name": "陆明", "description": "青衣", "entity_key": "player_main",
    })[0]


def completed_batch(tmp_path, user, game):
    with SessionLocal.begin() as db:
        job = PortraitImageGenerationJob(
            game_id=game, user_id=user,
            request_json={"operation": "candidate_batch", "origin_revision": None},
            status="succeeded",
        )
        db.add(job)
        db.flush()
        key = job.job_id
        batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=key, mode="initial")
        db.add(batch)
        db.flush()
        bid = batch.batch_id
        chosen = picture(
            db, tmp_path, game, "character", "陆明", "player_main",
            metadata_json={"batch_id": bid, "slot_index": 0},
        )
        job.image_id = chosen
        db.add(PortraitCandidateSlot(batch_id=bid, slot_index=0, image_id=chosen, status="ready"))
        db.merge(PortraitSelection(game_id=game, image_id=chosen, is_user_selected=True))
    return key, bid, chosen


@pytest.fixture
def portrait_root(tmp_path, monkeypatch):
    # The SQL barrier needs a second connection, unlike the single-connection SDK fixture.
    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")


@pytest.mark.asyncio
@pytest.mark.usefixtures("portrait_root")
@pytest.mark.parametrize("rewound", [False, True])
@pytest.mark.parametrize("damage", ["malformed", "binary", "deep"])
async def test_portrait_receipts_require_verifiable_metadata_after_rewind(tmp_path, rewound, damage):
    user, game = _create_owned_fixture(language="zh")
    _, _, chosen = completed_batch(tmp_path, user, game)
    if rewound:
        point = SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
        assert rewind(user, game, point)
    async with receipts.asgi({"Authorization": f"Bearer {create_token(user)}"}) as client:
        selected = await client.get(f"/api/images/character/selection?game_id={game}")
        assert selected.status_code == 200 and selected.json()["image_id"] == chosen
    raw = {"malformed": "{", "binary": b"\xff", "deep": "[" * 1500 + "]" * 1500}[damage]
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("UPDATE images SET metadata_json=? WHERE image_id=?", (raw, chosen))

    async with receipts.asgi({"Authorization": f"Bearer {create_token(user)}"}) as client:
        batch = await client.get(f"/api/images/character/candidates?game_id={game}")
        assert batch.status_code == 200
        if rewound:
            assert batch.json() is None
        else:
            assert batch.json()["selected_image_id"] == chosen
        choice = await client.get(f"/api/images/character/selection?game_id={game}")
        assert choice.status_code == 200
        if rewound:
            # The batch and slot are part of the saved fingerprint. Do not
            # expose an unverified ID or destroy the recorded selection.
            assert choice.json() is None
            with SessionLocal() as db:
                assert db.get(PortraitSelection, game).image_id == chosen
        else:
            assert choice.json()["image_id"] == chosen


def test_selection_read_preserves_a_pending_choice_without_forcing_a_flush(tmp_path):
    user, game = _create_owned_fixture(language="zh")
    _, _, first = completed_batch(tmp_path, user, game)
    with SessionLocal.begin() as db:
        second = picture(db, tmp_path, game, "character", "陆明", "player_main")
    with SessionLocal(autoflush=False) as db:
        choice = db.get(PortraitSelection, game)
        choice.image_id = second
        assert selected_portrait(db, game).image_id == second
        assert choice in db.dirty
        db.rollback()
        assert selected_portrait(db, game).image_id == first


@pytest.mark.asyncio
@pytest.mark.usefixtures("portrait_root")
@pytest.mark.parametrize(
    "action, read",
    [(action, table) for action in ("poll", "initial", "retry") for table in ("portrait_candidate_slots", "images")]
    + [("selection", "images")],
)
async def test_portrait_response_cannot_mix_branches_during_rewind(tmp_path, action, read):
    user, game = _create_owned_fixture(language="zh")
    with SessionLocal.begin() as db:
        # A manually selected variant cannot be recovered by falling back to the primary.
        previous = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=False)
        db.add(PortraitSelection(game_id=game, image_id=previous, is_user_selected=True))
    point = SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
    _, bid, chosen = completed_batch(tmp_path, user, game)
    root = "/api/images/character"
    path = f"{root}/candidates?game_id={game}"
    choice = f"{root}/selection?game_id={game}"
    engine = SessionLocal.kw["bind"]
    fired = False

    def restore_before_read(conn, cursor, statement, *args):
        nonlocal fired
        if not fired and f"FROM {read}" in statement:
            fired = True
            assert rewind(user, game, point)

    async with receipts.asgi({"Authorization": f"Bearer {create_token(user)}"}) as client:
        before = await client.get(path)
        assert before.status_code == 200 and before.json()["selected_image_id"] == chosen
        event.listen(engine, "before_cursor_execute", restore_before_read)
        try:
            if action == "selection":
                response = await client.get(choice)
            elif action == "poll":
                response = await client.get(path)
            elif action == "initial":
                response = await client.post(f"{root}/candidates", json={"game_id": game, "mode": "initial"})
            else:
                response = await client.post(f"{root}/candidates/{bid}/retry")
        finally:
            event.remove(engine, "before_cursor_execute", restore_before_read)
        assert fired
        selected = await client.get(choice)
        assert selected.status_code == 200 and selected.json()["image_id"] == previous
        if action == "selection":
            assert response.status_code == 200 and response.json() == selected.json()
        elif action == "poll":
            assert response.status_code == 200 and response.json() is None
        else:
            assert response.status_code == 409


@pytest.mark.parametrize("mode", ["candidate", "single"])
@pytest.mark.parametrize("timing", ["queued", "running"])
def test_old_work_cannot_select_a_new_portrait_after_confirmation(slow_models, mode, timing):
    started, release, expired = slow_models
    # Let a real reader commit a rewind while up to three SDK requests are blocked.
    previous = SessionLocal.kw["bind"]
    engine = create_engine(previous.url, pool_size=5)
    SessionLocal.configure(bind=engine)
    try:
        user, game = _create_owned_fixture(language="zh")
        point = SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
        assert point
        with SessionLocal() as db:
            key = enqueue(db, user, game, mode).job_id
        with ThreadPoolExecutor(max_workers=1) as workers:
            if timing == "running":
                work = workers.submit(run_portrait_image_job, key)
            try:
                if timing == "running":
                    assert started.wait(4)
                rewind(user, game, point)
            finally:
                release.set()
            if timing == "queued":
                run_portrait_image_job(key)
                assert not started.is_set()
            else:
                work.result(timeout=10)
                assert not expired.is_set()
        with SessionLocal() as db:
            assert selected_portrait(db, game) is None
            assert db.query(Image).filter_by(game_id=game, is_active=True).count() == 0
            assert db.get(PortraitImageGenerationJob, key).status == "failed"
            assert candidate_batch_state(db, game, user) is None
            fresh = enqueue(db, user, game, mode)
            assert fresh.job_id != key and fresh.status == "queued"
            assert enqueue(db, user, game, mode).job_id == fresh.job_id
        run_portrait_image_job(fresh.job_id)
        with SessionLocal() as db:
            assert selected_portrait(db, game) is not None
            assert db.get(PortraitImageGenerationJob, fresh.job_id).status == "succeeded"
    finally:
        SessionLocal.configure(bind=previous)
        engine.dispose()


@pytest.mark.asyncio
async def test_completed_batch_is_hidden_but_an_exact_restored_selection_remains_editable(tmp_path, slow_models):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明")
    points = SavePointRepository()
    empty = points.create_save_point(game, user, player)
    key, bid, chosen = completed_batch(tmp_path, user, game)
    populated = points.create_save_point(game, user, player)
    with SessionLocal() as db:
        assert candidate_batch_state(db, game, user).selected_image_id == chosen
        assert (await get_character_portrait_job(key, db, user)).image_id == chosen
    rewind(user, game, empty)
    with SessionLocal() as db:
        assert candidate_batch_state(db, game, user) is None
        assert await get_latest_character_portrait_job(game, db, user) is None
        with pytest.raises(HTTPException) as stale:
            await get_character_portrait_job(key, db, user)
        assert stale.value.status_code == 409
        with pytest.raises(HTTPException) as retry:
            retry_candidate_batch(db, bid, user)
        assert retry.value.status_code == 409
        fresh = enqueue_candidate_batch(db, user, game, "initial")
        assert fresh.job_id != key
    rewind(user, game, populated)
    with SessionLocal() as db:
        assert candidate_batch_state(db, game, user) is None
        assert is_selectable_candidate(db, game, chosen)
        job, reused = PortraitImageJobService(db).enqueue(user, {
            "game_id": game, "operation": "regenerate", "source_image_id": chosen,
        })
        assert not reused and job.request_json["source_batch_id"] == bid
        current = enqueue_candidate_batch(db, user, game, "initial")
        assert current.job_id not in {key, fresh.job_id}


@pytest.mark.parametrize("mode", ["candidate", "single"])
def test_unknown_rewind_allows_a_fresh_portrait_only_on_the_new_branch(tmp_path, slow_models, mode):
    from src.database.models import GameState

    previous = SessionLocal.kw["bind"]
    engine = create_engine(previous.url, pool_size=5)
    SessionLocal.configure(bind=engine)
    try:
        user, game = _create_owned_fixture(language="zh")
        points = SavePointRepository()
        point = points.create_save_point(game, user, PlayerState(player_name="陆明"))
        assert point
        with SessionLocal.begin() as db:
            db.get(GameState, point).collection_images = None
            old = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
            db.add(PortraitSelection(game_id=game, image_id=old, is_user_selected=True))
        current = confirm(game, user, point)
        with SessionLocal() as db:
            assert selected_portrait(db, game) is None
            key = enqueue(db, user, game, mode).job_id
        slow_models[1].set()
        run_portrait_image_job(key)
        with SessionLocal() as db:
            job = db.get(PortraitImageGenerationJob, key)
            assert job.status == "succeeded"
            chosen = selected_portrait(db, game)
            assert chosen is not None and chosen.image_id != old
            if mode == "candidate":
                assert candidate_batch_state(db, game, user).selected_image_id == chosen.image_id
        saved = points.create_save_point(game, user, current)
        source, _ = points.select_save_point(saved, user)
        assert {ref.image_id for ref in source.images} == {chosen.image_id}
    finally:
        SessionLocal.configure(bind=previous)
        engine.dispose()


def test_unknown_rewind_rejects_stale_single_portrait_as_a_redraw_source(tmp_path, slow_models):
    from src.database.models import GameState

    user, game = _create_owned_fixture(language="zh")
    point = SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
    with SessionLocal.begin() as db:
        db.get(GameState, point).collection_images = None
        old = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
    rewind(user, game, point)
    with SessionLocal() as db:
        assert not is_selectable_candidate(db, game, old)
        with pytest.raises(ValueError):
            PortraitImageJobService(db).enqueue(user, {
                "game_id": game, "entity_name": "陆明", "entity_key": "player_main",
                "source_image_id": old, "operation": "regenerate",
            })
    assert not slow_models[0].is_set()


@pytest.mark.parametrize("mode", ["queued", "completed"])
@pytest.mark.parametrize("damage", ["clean", "boolean", "context", "bad_branch", "json", "bad_date"])
def test_initial_retry_never_replaces_an_unverifiable_batch(tmp_path, mode, damage):
    user, game = _create_owned_fixture(language="zh")
    if mode == "completed":
        job_id, batch_id, _ = completed_batch(tmp_path, user, game)
    else:
        with SessionLocal() as db:
            job_id = enqueue_candidate_batch(db, user, game, "initial").job_id
            batch_id = db.query(PortraitCandidateBatch.batch_id).filter_by(job_id=job_id).scalar()
    with SessionLocal.begin() as db:
        job = db.get(PortraitImageGenerationJob, job_id)
        status = job.status
        changes = {
            "boolean": {"origin_revision": False}, "context": {"extra_context": ["old"]},
            "bad_branch": {"save_branch": ["old"]},
        }
        if damage in changes:
            job.request_json = {**job.request_json, **changes[damage]}
        elif damage != "clean":
            field = "request_json" if damage == "json" else "created_at"
            db.connection().exec_driver_sql(
                f"UPDATE portrait_image_generation_jobs SET {field}=? WHERE job_id=?", (b"\xff", job_id),
            )
    with SessionLocal() as db:
        if damage == "clean":
            assert enqueue_candidate_batch(db, user, game, "initial").job_id == job_id
        else:
            with pytest.raises(HTTPException) as exc:
                enqueue_candidate_batch(db, user, game, "initial")
            assert exc.value.status_code == 409
            with pytest.raises(HTTPException) as exc:
                retry_candidate_batch(db, batch_id, user)
            assert exc.value.status_code == 409
    with SessionLocal() as db:
        assert db.query(PortraitImageGenerationJob.status).filter_by(game_id=game).all() == [(status,)]
        assert db.query(PortraitCandidateBatch.batch_id).filter_by(game_id=game).all() == [(batch_id,)]
        if mode == "completed":
            assert enqueue_candidate_batch(db, user, game, "fresh").job_id != job_id
