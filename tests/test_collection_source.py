"""Collection requests must address the story the reader actually saw."""

import asyncio
from uuid import uuid4

import pytest

from src.api.session_store import session_store
from src.database.models import CollectionImageJob, GameState, SessionLocal
from src.game.state import PlayerState
from tests import collection_panel
from tests import test_collection_image_receipts as receipts

panel = collection_panel.panel
pytestmark = pytest.mark.integration
slow_models = receipts.slow_models
BRANCH = "X-Story-Source-Branch"


def save(game, state):
    with SessionLocal.begin() as db:
        db.add(GameState(game_id=game, week=state.week, age=state.age, state_json=state.to_dict()))


def test_poll_projects_only_the_newest_snapshot_even_with_bad_archived_json(panel):
    from sqlalchemy import text

    from src.services.collection_image_jobs import _saved_scope, _scope

    _, _, state, game = panel
    with SessionLocal.begin() as db:
        # SQLite can evaluate JSON_EXTRACT before applying ORDER BY / LIMIT.
        db.execute(text(
            "INSERT INTO game_states (game_id, week, age, state_json) "
            "VALUES (:game, 1, 27, :damaged)"
        ), {"game": game, "damaged": "{"})
    state.save_branch = uuid4().hex
    state.character_settings["story_origin"] = {"revision": 7}
    save(game, state)
    with SessionLocal() as db:
        assert _saved_scope(db, game, state.save_branch) == _scope(state)


@pytest.mark.parametrize("source", [None, "original", "f" * 32])
def test_rewound_collection_rejects_unbound_and_stale_requests_before_any_action(panel, source):
    client, base, state, game = panel
    state.save_branch = uuid4().hex
    save(game, state)
    headers = {} if source is None else {BRANCH: source}
    actions = [
        ("GET", "", None),
        ("GET", "/details", None),
        ("GET", "/image-jobs/old", None),
        ("POST", "/recognize-entities", {}),
        ("POST", "/add-entities", {"items": [], "characters": [], "landmarks": []}),
        ("POST", "/items/铜镜/regenerate-image", {"feedback": "保留花纹"}),
        ("POST", "/characters/小林/regenerate-image", {"feedback": "保留发色"}),
    ]
    for group, name in (("characters", "小林"), ("items", "铜镜"), ("landmarks", "旧桥")):
        actions.extend([
            ("POST", f"/{group}/create", {"name": "过期操作"}),
            ("POST", f"/{group}/{name}/generate-description", None),
            ("POST", f"/{group}/{name}/generate-image", None),
            ("DELETE", f"/{group}/{name}", None),
        ])
    for method, path, body in actions:
        response = client.request(method, base + path, headers=headers, json=body)
        assert response.status_code == 409, path
        assert response.json()["detail"]["code"] == "stale_collection_source"
    assert "铜镜" in state.items and "小林" in state.characters and "旧桥" in state.landmarks
    with SessionLocal() as db:
        assert not db.query(CollectionImageJob).filter_by(game_id=game).count()
    current = {BRANCH: state.save_branch}
    assert client.get(base + "/details", headers=current).status_code == 200
    assert client.delete(base + "/items/铜镜", headers=current).status_code == 200


def test_original_remains_compatible_but_not_if_a_different_worker_restored_the_save(panel):
    client, base, state, game = panel
    assert client.get(base).status_code == 200
    assert client.get(base, headers={BRANCH: "original"}).status_code == 200
    for raw in ([""], ["invalid"], ["original", "original"]):
        assert client.get(base, headers=[(BRANCH, v) for v in raw]).status_code == 400
    newer = PlayerState.from_dict(state.to_dict())
    newer.save_branch = uuid4().hex
    save(game, newer)
    assert client.delete(base + "/items/铜镜").status_code == 409
    assert "铜镜" in state.items


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rewind", "revision"])
async def test_a_running_legacy_receipt_keeps_its_original_scope_across_completion(
    slow_models, change,
):
    started, release, expired = slow_models
    with receipts.reader() as (game, user, auth):
        state = session_store.get(game, user).game_loop.get_state()
        if change == "rewind":
            state.save_branch = uuid4().hex
        else:
            state.character_settings["story_origin"] = {"revision": 2}
        save(game, state)
        base = f"/api/collection/{game}"
        path = base + "/items/木盒/generate-image"
        op = receipts.headers()
        async with receipts.asgi({**auth, BRANCH: state.save_branch or "original"}) as client:
            first = await client.post(path, headers=op)
            job = first.json()["data"]["job_id"]
            try:
                assert await asyncio.to_thread(started.wait, 5)
                with SessionLocal.begin() as db:
                    row = db.get(CollectionImageJob, job)
                    scope = row.source_scope
                    assert row.active_key.startswith(scope)
                    # An old worker records the scope only inside its active key.
                    row.source_scope = None
                detail = await client.get(base + "/details")
                assert job in detail.text
                replay = await client.post(path, headers=op)
                assert replay.status_code == 202 and replay.json()["data"]["job_id"] == job
                current = await client.get(base + "/image-jobs/" + job)
                assert current.status_code == 200 and current.json()["status"] == "running"
            finally:
                release.set()
            assert (await receipts.result(client, base, job))["status"] == "succeeded"
            with SessionLocal() as db:
                row = db.get(CollectionImageJob, job)
                assert row.source_scope == scope and row.active_key is None
            assert not expired.is_set()
            state.save_branch = uuid4().hex
            save(game, state)
            moved = await client.get(base + "/image-jobs/" + job, headers={BRANCH: state.save_branch})
            assert moved.status_code == 409 and "image_id" not in moved.text


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rewind", "revision"])
async def test_current_source_cannot_replay_or_read_an_older_terminal_receipt(slow_models, change):
    slow_models[1].set()
    with receipts.reader() as (game, user, auth):
        state = session_store.get(game, user).game_loop.get_state()
        base = f"/api/collection/{game}"
        path = base + "/items/木盒/generate-image"
        operation = receipts.headers()
        async with receipts.asgi(auth) as client:
            response = await client.post(path, headers=operation)
            assert response.status_code == 202
            job = response.json()["data"]["job_id"]
            assert (await receipts.result(client, base, job))["status"] == "succeeded"
            # A pre-upgrade row is recoverable only while still on the original story.
            with SessionLocal.begin() as db:
                receipt = db.get(CollectionImageJob, job)
                assert receipt.source_scope
                receipt.source_scope = None
            assert (await receipts.result(client, base, job))["status"] == "succeeded"
            if change == "rewind":
                state.save_branch = uuid4().hex
            else:
                state.character_settings["story_origin"] = {"revision": 2}
            save(game, state)
            current = {BRANCH: state.save_branch or "original"}
            old = await client.get(base + "/image-jobs/" + job, headers=current)
            assert old.status_code == 409 and "image_id" not in old.text
            assert (await client.post(path, headers={**operation, **current})).status_code == 409
            fresh = await client.post(path, headers={**receipts.headers(), **current})
            assert fresh.status_code == 202
            key = fresh.json()["data"]["job_id"]
            assert key != job
            status = await client.get(base + "/image-jobs/" + key, headers=current)
            assert status.status_code == 200 and status.json()["status"] == "succeeded"
            # The new terminal receipt also needs its own durable scope.
            state.save_branch = uuid4().hex
            save(game, state)
            latest = {BRANCH: state.save_branch}
            assert (await client.get(base + "/image-jobs/" + key, headers=latest)).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("sync", [True, False])
async def test_opening_preview_during_image_receipt_read_hides_the_old_image(
    slow_models, bound, sync,
):
    from sqlalchemy import create_engine, event

    from src.api.services.save_point_preview import open_preview
    from src.database.singletons import get_game_db

    # The second reader must be able to open a preview while the first
    # reader still holds the statement that selected the old receipt.
    original = SessionLocal.kw["bind"]
    engine = create_engine(original.url, pool_size=3, max_overflow=0)
    SessionLocal.configure(bind=engine)
    previews = []
    try:
        with engine.connect() as db:
            assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
        with receipts.reader() as (game, user, auth):
            state = session_store.get(game, user).game_loop.get_state()
            prior = state.model_copy(deep=True)
            prior.items.pop("木盒")
            point = get_game_db().create_save_point(game, user, prior)
            save(game, state)
            image = receipts.seed_image(game, "item", "木盒")
            base = f"/api/collection/{game}"
            path = base + "/items/木盒/generate-image"
            headers = {BRANCH: "original"} if bound else {}
            async with receipts.asgi(auth) as client:
                first = await client.post(path, headers={**receipts.headers(), **headers})
                assert first.status_code == 202
                job = first.json()["data"]["job_id"]
                assert (await receipts.result(client, base, job))["image_id"] == image

                def switch(conn, cursor, statement, *args):
                    if not previews and "FROM collection_image_jobs" in statement and (
                        "WHERE collection_image_jobs.job_id =" in statement if sync else
                        "WHERE collection_image_jobs.game_id =" in statement
                        and "collection_image_jobs.job_id =" in statement
                    ):
                        previews.append(open_preview(point, user))

                event.listen(engine, "after_cursor_execute", switch)
                try:
                    if sync:
                        reply = await client.post(path, headers={**headers, "X-Operation-ID": job})
                    else:
                        reply = await client.get(base + "/image-jobs/" + job, headers=headers)
                finally:
                    event.remove(engine, "after_cursor_execute", switch)
                assert len(previews) == 1 and "木盒" not in previews[0].game_loop.player_state.items
                assert reply.status_code == 409 and "image_id" not in reply.text
                with SessionLocal() as db:
                    receipt = db.get(CollectionImageJob, job)
                    assert receipt.status == "succeeded" and receipt.image_id == image
    finally:
        for preview in previews:
            preview.game_loop.shutdown()
            preview.game_loop.ai_generator.ai_client.client.close()
        SessionLocal.configure(bind=original)
        engine.dispose()
