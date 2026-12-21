"""A temporary view never grants a stale worker permission to switch branches."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from src.ai.models import GameEvent
from src.api.session_store import session_store
from src.database.models import (
    DailyRecommendedPrefetch,
    Game,
    GameState,
    SceneImage,
    SessionLocal,
)
from src.database.singletons import get_game_db
from src.services.image.scene_source import scene_source
from src.services.story_voice_reading import normalize_text_hash
from src.services.story_voice_repository import StoryVoiceReadingRepository
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import ORIGINAL, REWRITE, saved_story
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.story_snapshot_fixture import client, install_newer, snapshots
from tests.test_daily_prefetch_commit import _claim, _next_event, _ready
from tests.test_story_commit_boundaries import add_scene, refuse_write

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


def make_history(game_id, user, loop, *, manual=True):
    if manual:
        point = get_game_db().create_save_point(game_id, user, loop.player_state, "原稿")
    else:
        with SessionLocal() as db:
            point = db.scalar(select(GameState.state_id).where(GameState.game_id == game_id))
    assert point
    loop.current_event = GameEvent.model_validate(
        {**loop.current_event.model_dump(), "revision": 2, "event_description": REWRITE}
    )
    loop.player_state.current_event_data = loop.current_event.model_dump()
    assert get_game_db().save_game_progress(game_id, loop.player_state)
    session = session_store.get(game_id, user)
    session.cache_sse_chunk(REWRITE)
    session.set_cached_options(0, 1, [{"text": "未来选项"}])
    return point


@asynccontextmanager
async def preview(api, game_id, user, point):
    reply = await api.get(f"/api/games/load-save-point/{point}")
    assert (
        reply.status_code == 200 and reply.json()["current_event"]["event_description"] == ORIGINAL
    )
    loaded = session_store.get(game_id, user)
    try:
        yield loaded, reply
    finally:
        loaded.game_loop.shutdown()


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("manual", [True, False])
async def test_only_explicit_confirmation_can_replace_the_saved_head(daily, manual):
    with saved_story(daily=daily) as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop, manual=manual)
        old = session_store.get(game_id, user)
        before = snapshots(game_id)
        url = f"/api/games/{game_id}"
        async with client(user) as api, preview(api, game_id, user, point) as (active, reply):
            assert active is not old and old.retired
            assert active.get_cached_options(0, 1) is None
            assert not active.get_cached_chunks_after(-1)
            assert (await api.post(url + "/save")).status_code == 409
            assert (await api.post(url + "/save-point")).status_code == 409
            assert (await api.post(url + "/regenerate", json={"language": "zh"})).status_code == 409
            assert snapshots(game_id) == before and not calls
            assert "no-store" in reply.headers["cache-control"]
            confirm = {"If-Match": reply.headers["etag"]}
            # Mixed deployments must never treat an ordinary save as a confirmed rewind.
            assert (await api.post(url + "/save", headers=confirm)).status_code == 409
            assert (await api.post(url + "/confirm-save-point")).status_code == 422
            assert snapshots(game_id) == before
            result = await api.post(url + "/confirm-save-point", headers=confirm)
            assert result.status_code == 200 and result.json()["success"]
            assert (await api.post(url + "/confirm-save-point", headers=confirm)).status_code == 409
            restored = snapshots(game_id)
            assert len(restored) == len(before) + 1
            assert restored[-1]["current_event_data"] == before[0]["current_event_data"]
            assert (
                get_game_db().load_saved_game(game_id, user)["current_event_data"]
                == restored[-1]["current_event_data"]
            )
            assert (await api.post(url + "/event-sync")).json()["event_description"] == ORIGINAL
            assert snapshots(game_id) == restored and not calls


@pytest.mark.parametrize(
    "failure", ["token", "foreign", "head", "deleted", "mutated", "session", "source", "ownership"]
)
async def test_change_between_preview_and_confirmation_aborts_without_touching_head(failure):
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        async with client(user) as api, preview(api, game_id, user, point) as (active, reply):
            token = reply.headers["etag"]
            if failure == "token":
                token = '"different-preview"'
            elif failure == "foreign":
                with saved_story() as (_, other, _, _):
                    async with client(other) as foreign:
                        assert (
                            await foreign.get(f"/api/games/load-save-point/{point}")
                        ).status_code == 404
                        denied = await foreign.post(
                            f"/api/games/{game_id}/confirm-save-point", headers={"If-Match": token}
                        )
                        assert denied.status_code in {404, 409}
                        assert snapshots(game_id)[-1]["current_event_data"]["revision"] == 2
                        return
            elif failure == "head":
                install_newer(game_id, loop)
            elif failure == "deleted":
                assert get_game_db().delete_save_point(point, user)
            elif failure == "source":
                with SessionLocal() as db:
                    selected = db.get(GameState, point)
                    selected.state_json = {**selected.state_json, "age": 100}
                    db.commit()
            elif failure == "ownership":
                with saved_story() as (_, other, _, _), SessionLocal() as db:
                    db.get(Game, game_id).user_id = other
                    db.commit()
            elif failure == "mutated":
                active.game_loop.player_state.established_facts.append({"fact": "未确认的修改"})
            else:
                assert session_store.remove(game_id, user)
            before = snapshots(game_id)
            denied = await api.post(f"/api/games/{game_id}/confirm-save-point", headers={"If-Match": token})
            assert denied.status_code == 409 and snapshots(game_id) == before and not calls


@pytest.mark.parametrize("path", ["save", "save-point"])
async def test_unselected_stale_session_cannot_move_head_with_an_ordinary_save(path):
    with saved_story() as (game_id, user, loop, calls):
        install_newer(game_id, loop)
        before = snapshots(game_id)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/{path}")
        assert response.status_code == 409 and snapshots(game_id) == before and not calls


@pytest.mark.parametrize("refused", [True, False])
async def test_rewind_publishes_only_matching_media_and_invalidates_prefetch_atomically(
    monkeypatch, refused
):
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        future = add_scene(game_id)
        with monkeypatch.context() as env:
            env.setenv("ENABLE_DAILY_RECOMMENDED_PREFETCH", "true")
            task, lease = _claim(loop, user)
        with SessionLocal() as db:
            for text, position in [(ORIGINAL, 1000), (REWRITE, 9000)]:
                StoryVoiceReadingRepository(db).upsert_progress(
                    user_id=user,
                    game_id=game_id,
                    day_index=1,
                    story_date="1421-04-11",
                    text_hash=normalize_text_hash(text),
                    voice_id="original",
                    speed=1.0,
                    paragraph_index=0,
                    position_ms=position,
                    completed=False,
                )
            db.commit()
        before = snapshots(game_id)
        async with client(user) as api, preview(api, game_id, user, point) as (active, reply):
            assert snapshots(game_id) == before
            confirm = {"If-Match": reply.headers["etag"]}
            url = f"/api/games/{game_id}/confirm-save-point"
            if refused:
                with refuse_write(game_id):
                    failed = await api.post(url, headers=confirm)
                assert failed.status_code == 503 or not failed.json()["success"]
                assert snapshots(game_id) == before and not calls
                assert _ready(task, lease, _next_event())
                with SessionLocal() as db:
                    assert db.get(SceneImage, future).source_key is None
                assert (await api.post(url, headers=confirm)).json()["success"]
                assert snapshots(game_id)[-1]["current_event_data"]["revision"] == 1
                return
            assert (await api.post(url, headers=confirm)).json()["success"]
            assert not _ready(task, lease, _next_event())
            saved = snapshots(game_id)[-1]
            with SessionLocal() as db:
                assert db.get(DailyRecommendedPrefetch, task).status == "invalidated"
                row = db.get(SceneImage, future)
                assert row is not None and not scene_source(saved, 0, 1).includes(row)
                text = saved["current_event_data"]["event_description"]
                progress = StoryVoiceReadingRepository(db).get_progress(
                    user, game_id, 1, normalize_text_hash(text), "original", 1.0
                )
                assert progress.position_ms == 1000 and not calls


async def test_an_allowed_browser_can_read_and_send_the_exact_confirmation_token():
    origin = "http://localhost:3000"
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        async with client(user) as api:
            api.headers["Origin"] = origin
            async with preview(api, game_id, user, point) as (_, reply):
                assert "etag" in reply.headers.get("Access-Control-Expose-Headers", "").lower()
                preflight = await api.options(
                    f"/api/games/{game_id}/confirm-save-point",
                    headers={
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "Authorization, If-Match",
                    },
                )
                assert preflight.status_code == 200
                assert preflight.headers["Access-Control-Allow-Origin"] == origin
                assert "if-match" in preflight.headers["Access-Control-Allow-Headers"].lower()
                assert not calls


@pytest.mark.parametrize("manual", [True, False])
async def test_no_projection_reset_during_preview_and_future_row_superseded_on_confirm(
    monkeypatch, manual
):
    from src.database.models import DailyWorldProjection
    from tests.test_daily_projection_serial_apply import _projection, _record

    with saved_story(current=False) as (game_id, user, loop, calls):
        database = get_game_db()
        if manual:
            point = database.create_save_point(game_id, user, loop.player_state)
        else:
            with SessionLocal() as db:
                point = db.scalar(select(GameState.state_id).where(GameState.game_id == game_id))
        assert point
        install_newer(game_id, loop)
        with SessionLocal() as db:
            future = _projection(game_id, _record(3), "ready")
            db.add(future)
            db.commit()
            row_id = int(future.projection_id)
        monkeypatch.setenv("ENABLE_DAILY_WORLD_PROJECTION_V1", "true")
        async with client(user) as api:
            reply = await api.get(f"/api/games/load-save-point/{point}")
            restored = session_store.get(game_id, user)
            try:
                assert reply.status_code == 200 and reply.json()["current_event"] is None
                with SessionLocal() as db:
                    assert db.get(DailyWorldProjection, row_id).status == "ready"
                confirmed = await api.post(
                    f"/api/games/{game_id}/confirm-save-point", headers={"If-Match": reply.headers["etag"]}
                )
                assert confirmed.json()["success"]
                with SessionLocal() as db:
                    assert db.get(DailyWorldProjection, row_id).status == "superseded"
                assert (
                    "rewind_from_state_id" not in snapshots(game_id)[-1]["world_projection_state"]
                )
                assert not calls
            finally:
                restored.game_loop.shutdown()


@pytest.mark.parametrize("path", ["save", "save-point"])
async def test_ordinary_snapshot_preserves_another_sessions_completed_enrichment(path):
    with saved_story() as (game_id, user, loop, calls):
        enriched = loop.player_state.model_copy(deep=True)
        enriched.established_facts.append({"fact": "守军核验了来人身份。"})
        assert get_game_db().save_game_progress(game_id, enriched)
        before = snapshots(game_id)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/{path}")
        assert response.status_code == 200 and response.json()["success"]
        assert snapshots(game_id) == [*before, before[-1]] and not calls


async def test_a_late_confirmation_cannot_commit_a_second_view_of_the_same_save_point():
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        before = snapshots(game_id)
        async with client(user) as api, preview(api, game_id, user, point) as (_, first):
            async with preview(api, game_id, user, point) as (_, second):
                assert first.headers["etag"] != second.headers["etag"]
                url = f"/api/games/{game_id}/confirm-save-point"
                late = await api.post(url, headers={"If-Match": first.headers["etag"]})
                assert late.status_code == 409 and snapshots(game_id) == before
                current = await api.post(url, headers={"If-Match": second.headers["etag"]})
                assert current.json()["success"] and not calls


@pytest.mark.parametrize("entry", ["active", "load", "sync"])
async def test_an_ordinary_frontend_resume_returns_to_the_committed_branch(entry):
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        assert get_game_db().set_active_game(user, game_id)
        before = snapshots(game_id)
        url = f"/api/games/{game_id}"
        async with client(user) as api, preview(api, game_id, user, point) as (pending, reply):
            path = {"active": "/api/games/active", "load": url, "sync": url + "/state"}[entry]
            resumed = await api.get(path)
            session = session_store.get(game_id, user)
            try:
                assert resumed.status_code == 200
                assert resumed.json()["current_event"]["event_description"] == REWRITE
                assert session is not pending and pending.retired
                expired = await api.post(url + "/confirm-save-point", headers={"If-Match": reply.headers["etag"]})
                assert expired.status_code == 409 and snapshots(game_id) == before
                assert (await api.post(url + "/event-sync")).json()["event_description"] == REWRITE
                assert (await api.post(url + "/save")).json()["success"]
                assert snapshots(game_id) == [*before, before[-1]] and not calls
            finally:
                if session is not pending:
                    session.game_loop.shutdown()


async def test_an_unconfirmed_browser_save_never_reports_success_after_a_failed_write():
    with saved_story() as (game_id, user, loop, calls):
        before = snapshots(game_id)
        async with client(user) as api:
            with refuse_write(game_id):
                response = await api.post(f"/api/games/{game_id}/save")
        # The deployed save button reports success for any 2xx response.
        assert response.status_code == 503 and snapshots(game_id) == before and not calls


async def test_only_a_durable_confirmation_switches_the_active_game():
    with saved_story() as (game_id, user, loop, calls):
        database = get_game_db()
        point = make_history(game_id, user, loop)
        with SessionLocal() as db:
            other = Game(user_id=user, initial_state=loop.player_state.to_dict())
            db.add(other)
            db.commit()
            other_id = int(other.game_id)
        assert database.set_active_game(user, other_id)
        before = snapshots(game_id)
        async with client(user) as api, preview(api, game_id, user, point) as (_, reply):
            assert database.get_active_game(user) == other_id
            url = f"/api/games/{game_id}/confirm-save-point"
            confirm = {"If-Match": reply.headers["etag"]}
            with refuse_write(game_id):
                assert (await api.post(url, headers=confirm)).status_code == 503
            assert database.get_active_game(user) == other_id
            assert snapshots(game_id) == before
            assert (await api.post(url, headers=confirm)).json()["success"]
            assert database.get_active_game(user) == game_id
            assert snapshots(game_id)[-1]["current_event_data"]["revision"] == 1
            assert not calls


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("PATCH", "character-settings", {"character_settings": {"name": "其他姓名"}}),
        ("PATCH", "settings", {"constraint_level": "fast"}),
        (
            "PATCH",
            "story-origin",
            {
                "expected_revision": 1,
                "story_origin": {
                    "revision": 1,
                    "start_date": "1421-04-10",
                    "starting_age": 25,
                    "era_description": "明代",
                    "life_stage_description": "壮年",
                    "world_context": "北方",
                },
            },
        ),
        ("PUT", "narrative-style", {"style_id": "chinese_classic_saga"}),
        ("GET", "regenerate-stream", None),
        ("GET", "event", None),
        ("POST", "event-sync", None),
        ("POST", "resume-view/acknowledge", None),
        ("POST", "choice", {"option_index": 0}),
        ("POST", "choice-sync", {"option_index": 0}),
        ("POST", "custom-choice", {"custom_text": "去城门看看"}),
        ("POST", "custom-choice-sync", {"custom_text": "去城门看看"}),
        ("POST", "rewrite", {"full_story": ORIGINAL, "user_instruction": "多写两句风景"}),
        ("POST", "rewrite-stream", {"full_story": ORIGINAL, "user_instruction": "多写两句风景"}),
    ],
)
async def test_unconfirmed_previews_never_authorize_gameplay_or_settings(method, path, payload):
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        before = snapshots(game_id)
        async with client(user) as api, preview(api, game_id, user, point) as (pending, reply):
            result = await api.request(method, f"/api/games/{game_id}/{path}", json=payload)
            assert (
                result.status_code == 409
                and result.json()["detail"] == "save_point_confirmation_required"
            )
            assert snapshots(game_id) == before and not calls
            assert session_store.get(game_id, user) is pending
            saved = await api.post(
                f"/api/games/{game_id}/confirm-save-point", headers={"If-Match": reply.headers["etag"]}
            )
            assert saved.status_code == 200


async def test_preview_uses_live_game_settings_and_is_not_a_projection_worker_target():
    with saved_story() as (game_id, user, loop, calls):
        point = make_history(game_id, user, loop)
        with SessionLocal() as db:
            game = db.get(Game, game_id)
            game.constraint_level = "fast"
            game.narrative_style_id = "chinese_classic_saga"
            db.commit()
        async with client(user) as api, preview(api, game_id, user, point) as (pending, reply):
            assert reply.json()["constraint_level"] == "fast"
            assert pending.game_loop.player_state.narrative_style_id == "chinese_classic_saga"
            assert pending not in session_store.get_game_sessions(game_id)
            result = await api.post(
                f"/api/games/{game_id}/confirm-save-point", headers={"If-Match": reply.headers["etag"]}
            )
            assert result.json()["success"] and not calls
            assert session_store.get_game_sessions(game_id) == [pending]
            assert (await api.get(f"/api/games/{game_id}")).json()["constraint_level"] == "fast"


@pytest.fixture
def local_generation(monkeypatch):
    """Exercise the real SDK created by the preview rather than the original game loop."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from config.settings import Settings, settings
    from tests.story_commit_fixture import GENERATION

    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(self.path)
            if len(requests) > len(GENERATION):
                self.send_error(400)
                return
            text, reason = GENERATION[len(requests) - 1]
            stream = body.get("stream")
            choice = {"index": 0, "finish_reason": reason}
            choice["delta" if stream else "message"] = {"role": "assistant", "content": text}
            payload = json.dumps(
                {
                    "id": "rewind",
                    "created": 1,
                    "model": body["model"],
                    "choices": [choice],
                    "object": "chat.completion.chunk" if stream else "chat.completion",
                }
            )
            if stream:
                payload = f"data: {payload}\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.end_headers()
            self.wfile.write(payload.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
        monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "0")
        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
        monkeypatch.delenv("MINIMAX_E2E_LOCAL_IMAGE", raising=False)
        monkeypatch.setattr(Settings, "IMAGE_API_KEY", None)
        monkeypatch.setattr(Settings, "SCENE_ANALYZER_API_KEY", None)
        monkeypatch.setattr(Settings, "SCENE_ANALYZER_BASE_URL", None)
        monkeypatch.setattr(Settings, "OPENAI_API_KEY", "local-test-only")
        monkeypatch.setattr(Settings, "OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setattr(settings, "CACHE_EVENTS", False)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-test-only")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "deepseek-v4-flash")
        monkeypatch.setattr(
            settings, "OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1"
        )
        worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield requests
        finally:
            server.shutdown()
            worker.join(timeout=3)


@pytest.mark.parametrize("route", ["event-sync", "event", "regenerate", "regenerate-stream"])
async def test_confirmed_rewind_can_generate_and_persist_once(local_generation, route):
    from src.api.services.generation_snapshot import GenerationSnapshot
    from tests.story_commit_fixture import OPTIONS, PROSE

    replace = route.startswith("regenerate")
    with saved_story(current=replace) as (game_id, user, loop, original_calls):
        database = get_game_db()
        point = database.create_save_point(game_id, user, loop.player_state)
        install_newer(game_id, loop)
        url = f"/api/games/{game_id}"
        async with client(user) as api:
            reply = await api.get(f"/api/games/load-save-point/{point}")
            session = session_store.get(game_id, user)
            try:
                assert reply.status_code == 200
                assert (
                    await api.post(url + "/confirm-save-point", headers={"If-Match": reply.headers["etag"]})
                ).json()["success"]
                # The generation preflight must accept the committed rewind in either mode.
                GenerationSnapshot.start(session.game_loop, game_id, session)
                if replace:
                    assert (await api.post(url + "/event-sync")).json()[
                        "event_description"
                    ] == ORIGINAL
                assert not local_generation
                if route in {"event", "regenerate-stream"}:
                    generated = await api.get(url + "/" + route)
                    assert "event: complete" in generated.text
                else:
                    generated = await api.post(url + "/" + route, json={"language": "zh"})
                assert generated.status_code == 200
                saved = snapshots(game_id)[-1]["current_event_data"]
                assert saved["event_description"] == PROSE
                assert [item["text"] for item in saved["options"]] == [
                    item["text"] for item in OPTIONS
                ]
                assert saved["revision"] == (2 if replace else 1)
                assert (await api.post(url + "/event-sync")).json() == saved
                assert local_generation == ["/v1/chat/completions"] * 3
                assert not original_calls
            finally:
                session.game_loop.shutdown()
