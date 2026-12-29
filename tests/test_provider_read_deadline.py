"""A provider may send one last byte, then go quiet before the deadline."""

import json
import socket
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import pytest

from src.ai.budgets import GenerationCallTracker, GenerationDeadlineExceeded, resolve_narrative_budget
from src.ai.client import AIClient
from src.ai.provider_attempts import ProviderWindow, _DeadlineBackend


@pytest.fixture
def reader(monkeypatch):
    # Peer ports identify SDK connections only when no forward proxy sits between them.
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    requests = []
    resume = threading.Event()
    partial = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            mode = request["messages"][-1]["content"]
            stream = request.get("stream")
            requests.append((mode, self.client_address[1]))
            if mode == "split-header":
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                time.sleep(0.42)
                self.wfile.write(b"Content-Type: application/json\r\n")
                partial.set()
                resume.wait(2)
                self.close_connection = True
                return
            if mode == "delayed-header":
                time.sleep(0.42)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            if mode in ("last-byte", "delayed-header", "silent"):
                self.send_header("Connection", "close")
                self.end_headers()
                if mode == "last-byte":
                    time.sleep(0.42)
                    self.wfile.write(b": keep-alive\n\n" if stream else b" ")
                partial.set()
                resume.wait(2)
                return

            data = json.dumps({
                "id": "local", "model": request["model"], "created": 1,
                "object": "chat.completion.chunk" if stream else "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "delta" if stream else "message": {"role": "assistant", "content": "Done."}}],
            }).encode()
            if stream:
                data = b"data: " + data + b"\n\ndata: [DONE]\n\n"
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if mode == "parallel":
                resume.wait(2)
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        client = AIClient(api_key="loopback", model="deepseek-v4-flash",
                          base_url=f"http://127.0.0.1:{server.server_port}/v1")
        try:
            assert client.call("test", "warm") == "Done."
            yield client, requests, resume, partial
        finally:
            resume.set()
            client.require_openai_client().close()
            server.shutdown()
            worker.join()


@pytest.mark.integration
@pytest.mark.parametrize("stream,mode", [
    (True, "last-byte"), (False, "last-byte"), (False, "split-header"),
    (True, "delayed-header"), (False, "silent"),
])
def test_last_bytes_do_not_renew_the_read_timeout(reader, stream, mode):
    client, requests, resume, partial = reader
    budget = resolve_narrative_budget("round", "generate", "expert", "zh")
    tracker = GenerationCallTracker(replace(budget, total_deadline_seconds=0.6))
    visible = []
    started = time.monotonic()
    with pytest.raises(GenerationDeadlineExceeded):
        client.call("test", mode, stream_callback=visible.append if stream else None,
                    generation_tracker=tracker)
    elapsed = time.monotonic() - started
    resume.set()
    assert partial.is_set() and not visible and tracker.total_calls == 1
    assert client.call("test", "after") == client.call("test", "again") == "Done."
    assert [name for name, _ in requests] == ["warm", mode, "after", "again"]
    assert requests[0][1] == requests[1][1] != requests[2][1] == requests[3][1]
    assert 0.45 < elapsed < 0.85


@pytest.mark.integration
def test_expiring_call_cannot_cancel_another_stream_on_the_same_client(reader):
    client, requests, resume, partial = reader
    tracker = GenerationCallTracker(resolve_narrative_budget("round", "generate", "expert", "zh"))
    other = client.stream("test", "parallel", generation_tracker=tracker)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            client.call("test", "last-byte", request_timeout=0.6, generation_tracker=tracker)
        elapsed = time.monotonic() - started
        resume.set()
        assert "".join(c.choices[0].delta.content for c in other) == "Done."
    finally:
        resume.set()
        other.close()
    assert partial.is_set() and tracker.total_calls == 2
    assert [name for name, _ in requests] == ["warm", "parallel", "last-byte"]
    assert requests[1][1] != requests[2][1]
    assert 0.45 < elapsed < 0.85


@pytest.mark.integration
@pytest.mark.parametrize("tracked", [False, True])
def test_connect_tunnel_cannot_restart_the_tls_deadline(monkeypatch, tracked):
    resume = threading.Event()
    hello = threading.Event()

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            time.sleep(0.42)
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.connection.settimeout(1)
            if self.connection.recv(1) == b"\x16":
                hello.set()
            resume.wait(2)

    with HTTPServer(("127.0.0.1", 0), Proxy) as server:
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{server.server_port}")
        client = AIClient(api_key="loopback", base_url="https://127.0.0.1:1/v1", model="deepseek-v4-flash")
        sdk = client.require_openai_client()
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            _ = sdk.chat.completions
            budget = resolve_narrative_budget("round", "generate", "expert", "zh")
            tracker = GenerationCallTracker(replace(budget, total_deadline_seconds=0.6)) if tracked else None
            started = time.monotonic()
            with pytest.raises(GenerationDeadlineExceeded if tracked else TimeoutError):
                client.call("test", "tunnel", request_timeout=None if tracked else 0.6, generation_tracker=tracker)
            elapsed = time.monotonic() - started
            assert hello.is_set()
            assert 0.45 < elapsed < 0.85
        finally:
            resume.set()
            sdk.close()
            server.shutdown()
            worker.join()


@pytest.mark.integration
def test_writes_on_a_reused_socket_respect_the_current_request_only():
    with socket.create_server(("127.0.0.1", 0)) as server:
        stream = _DeadlineBackend().connect_tcp(*server.getsockname(), timeout=1)
        try:
            with server.accept()[0] as peer:
                peer.settimeout(1)
                with ProviderWindow(None, time.monotonic() + 0.6).sending():
                    stream.write(b"a", timeout=3)
                    assert peer.recv(1) == b"a"
                    assert 0 < stream.get_extra_info("socket").gettimeout() <= 0.61
                with pytest.raises(TimeoutError), ProviderWindow(None, time.monotonic() - 1).sending():
                    stream.write(b"x", timeout=3)
                with ProviderWindow(None, None).sending():
                    stream.write(b"b", timeout=2)
                    assert peer.recv(1) == b"b"
                    assert stream.get_extra_info("socket").gettimeout() == 2
        finally:
            stream.close()


@pytest.mark.integration
def test_slow_peer_cannot_renew_a_large_request_body_write():
    from src.ai.provider_attempts import httpcore

    with socket.create_server(("127.0.0.1", 0)) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stream = _DeadlineBackend().connect_tcp(*server.getsockname(), timeout=1)
        stream.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        with server.accept()[0] as peer:
            peer.settimeout(1)
            done = threading.Event()

            def consume_slowly():
                while not done.wait(0.015):
                    if not peer.recv(8192):
                        return

            worker = threading.Thread(target=consume_slowly)
            worker.start()
            try:
                body = b"x" * (1024 * 1024)
                started = time.monotonic()
                with pytest.raises((TimeoutError, httpcore.WriteTimeout)):
                    with ProviderWindow(None, started + 0.3).sending():
                        stream.write(body, timeout=3)
                assert 0.2 < time.monotonic() - started < 0.6
            finally:
                done.set()
                stream.close()
                worker.join()
