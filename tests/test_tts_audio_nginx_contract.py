"""Deployment contracts for narration audio and progress checkpoints."""

import json
import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]


ROOT = Path(__file__).resolve().parents[1]
NAMES = ("ecs-nginx.conf", "ecs-nginx-http.conf")


@pytest.mark.parametrize("name", NAMES)
def test_progress_keepalive_outlasts_checkpoint_but_expires_before_uvicorn(name: str) -> None:
    """A five-second PATCH must not reuse a connection just as Uvicorn closes it."""
    source = (ROOT / "nginx" / name).read_text(encoding="utf-8")
    backend = re.search(r"^\s*upstream\s+backend\s*\{([^}]+)\}", source, re.MULTILINE)
    assert backend, "expected a named backend upstream"
    timeout = re.search(r"^\s*keepalive_timeout\s+(\d+)s;", backend[1], re.MULTILINE)
    assert timeout, "set the upstream idle timeout, separate from the client timeout"

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    command = json.loads(next(line[4:] for line in reversed(dockerfile.splitlines()) if line.startswith("CMD ")))
    assert command[0] == "uvicorn" and "--timeout-keep-alive" in command
    server_idle = int(command[command.index("--timeout-keep-alive") + 1])
    checkpoint_seconds = 5
    assert checkpoint_seconds < int(timeout[1]) < server_idle


def _audio_location(source: str) -> str:
    match = re.search(
        r"location /api/voice-reading/audio/ \{(?P<block>.*?)^        \}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match, "voice-reading audio must have its own Nginx location"
    return match.group("block")


def test_ecs_nginx_isolates_voice_audio_from_sse_transport() -> None:
    """An audio location must retain Range validators without SSE websocket behavior."""
    for name in NAMES:
        block = _audio_location((ROOT / "nginx" / name).read_text(encoding="utf-8"))

        assert "proxy_pass http://backend/api/voice-reading/audio/;" in block
        assert "proxy_set_header Range $http_range;" in block
        assert "proxy_set_header If-Range $http_if_range;" in block
        assert 'proxy_set_header Upgrade "";' in block
        assert 'proxy_set_header Connection "";' in block
        assert "proxy_buffering on;" in block
        assert "proxy_buffering off" not in block
