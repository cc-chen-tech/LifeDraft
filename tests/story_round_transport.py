"""Exercise the complete round generator against an isolated SDK HTTP endpoint."""

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

from config.feature_flags import reset_features, set_feature
from src.ai.budgets import GenerationCallTracker, resolve_narrative_budget
from src.ai.client import AIClient
from src.ai.option_generator import OptionGenerator
from src.ai.story_generator import StoryGenerator
from src.game.daily_timeline import build_daily_timeline
from src.game.world_model import WorldModel


@contextmanager
def round_settings():
    flags = {
        "ENABLE_SOFT_NARRATIVE_LENGTHS": "true",
        "ENABLE_UNIFIED_NARRATIVE_BUDGETS": "false",
        "ENABLE_CONSTRAINT_HARNESS": "true",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
    }
    saved = {key: os.environ.get(key) for key in flags}
    os.environ.update(flags)
    reset_features()
    set_feature("model_fallback", False)
    try:
        yield
    finally:
        reset_features()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def round_transport(*responses, quality="expert", day=1, language="zh"):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            if self.path != "/v1/chat/completions" or len(requests) > len(responses):
                self.send_error(400, "unexpected provider request")
                return
            response = responses[len(requests) - 1]
            if isinstance(response, int):
                self.send_error(response)
                return
            finish = "stop"
            if isinstance(response, tuple):
                response, finish = response
            message = {"role": "assistant", "content": response}
            reply = json.dumps(
                {
                    "id": "local",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            client = AIClient(
                "offline", "deepseek-v4-flash", f"http://127.0.0.1:{server.server_port}/v1"
            )
            with client.require_openai_client():
                generator = StoryGenerator(client, quality)
                tracker = GenerationCallTracker(
                    resolve_narrative_budget("round", "generate", quality, language)
                )
                chunks = []
                args = dict(
                    player_state={
                        "timeline": build_daily_timeline(start_date="2026-08-12", day_index=day),
                        "timeline_version": 2,
                        "week": 19,
                        "current_round": 0,
                        "player_name": "林岚" if language == "zh" else "Mara",
                        "age": 28,
                    },
                    language=language,
                    round_number=0,
                    round_context="",
                    stream_callback=chunks.append,
                    character_settings={"era": {"year": 2026, "era_description": "2026年上海"}},
                    world_model=WorldModel(),
                    option_generator=OptionGenerator(client),
                    generation_tracker=tracker,
                )
                yield generator.generate_round_event, args, tracker, requests, chunks
        finally:
            server.shutdown()
            worker.join(timeout=2)
