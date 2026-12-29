"""Exercise the real collection routes and text SDK with an isolated SQLite save."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from config.settings import settings
from scripts.model_smoke import _create_owned_fixture
from src.api.deps import create_token
from src.api.main import app
from src.api.session_store import session_store
from src.database.models import Base, GameState, SessionLocal
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from src.game.state import PlayerState


@pytest.fixture
def slow_models(tmp_path):
    started, release, expired = Event(), Event(), Event()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if not started.is_set():
                started.set()
                if not release.wait(5):
                    expired.set()
            content = '{"name":"纸鸢","description":"系着青绳"}'
            choice = {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
            data = json.dumps(
                {
                    "id": "local",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "local",
                    "choices": [choice],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        engine = create_engine(
            f"sqlite:///{tmp_path / 'reader.db'}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1,
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        previous = SessionLocal.kw["bind"]
        SessionLocal.configure(bind=engine)
        config = {
            "OPENAI_API_KEY": "loopback",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
            "IMAGE_STORAGE_TYPE": "local",
            "IMAGE_LOCAL_PATH": tmp_path,
        }
        old = {key: vars(settings)[key] for key in config if key in vars(settings)}
        vars(settings).update(config)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield started, release, expired
        finally:
            release.set()
            server.shutdown()
            thread.join(2)
            for key in config:
                vars(settings).pop(key, None)
            vars(settings).update(old)
            SessionLocal.configure(bind=previous)
            engine.dispose()


@contextmanager
def reader():
    user, game = _create_owned_fixture(language="zh")
    loop = GameLoop(language="zh")
    loop.game_id = game
    loop.player_state = PlayerState(
        player_name="陆明",
        age=27,
        characters={"友人": {"name": "友人", "affinity": 65}},
        items={"木盒": {"name": "木盒", "description": "木盒"}},
        landmarks={"古桥": {"name": "古桥", "description": "古桥"}},
        round_history=[{"event_description": "友人在古桥边拾得纸鸢。"}],
    )
    assert get_game_db().save_game_progress(game, loop.player_state)
    session_store.put(game, loop, user_id=user, language="zh")
    try:
        yield game, user, {"Authorization": f"Bearer {create_token(user)}"}
    finally:
        current = session_store.get(game, user)
        session_store.remove(game, user)
        if current and current.game_loop is not loop:
            current.game_loop.shutdown()
            current.game_loop.ai_generator.ai_client.client.close()
        loop.shutdown()
        loop.ai_generator.ai_client.client.close()


def asgi(headers):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


def latest(game):
    with SessionLocal() as db:
        return (
            db.query(GameState)
            .filter_by(game_id=game)
            .order_by(GameState.state_id.desc())
            .first()
            .state_json
        )


def save(game, data):
    with SessionLocal.begin() as db:
        db.add(
            GameState(
                game_id=game, week=data.get("week", 0), age=data.get("age", 27), state_json=data
            )
        )
