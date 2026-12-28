"""Provider HTTP responses for tests of the complete story pipeline."""

import json
import logging
from contextlib import contextmanager

import httpx
import openai

from scripts.model_smoke import ModelEventCollector
from src.ai.generator import EventGenerator


@contextmanager
def provider(*parts):
    """Keep the real SDK, application client, telemetry and text/stream parsers."""
    requests = []
    collector = ModelEventCollector()
    logger = logging.getLogger("model")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(collector)

    def handle(request):
        body = json.loads(request.content)
        requests.append((body, request.extensions["timeout"]["read"]))
        assert len(requests) <= len(parts), "unexpected extra provider call"
        part = parts[len(requests) - 1]
        if isinstance(part, httpx.Response):
            return part
        text, reason = part
        chunk = {"id": "test", "model": body["model"], "created": 1}
        chunk["usage"] = {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}
        choice = {"index": 0, "finish_reason": reason}
        if body.get("stream"):
            choice["delta"] = {"content": text}
            chunk.update(object="chat.completion.chunk", choices=[choice])
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        choice["message"] = {"role": "assistant", "content": text}
        chunk.update(object="chat.completion", choices=[choice])
        return httpx.Response(200, json=chunk)

    try:
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            generator = EventGenerator(
                api_key="test-only", model="deepseek-v4-flash", use_cache=False
            )
            generator.ai_client.client = openai.OpenAI(
                api_key="test-only",
                base_url="https://test.invalid/v1",
                http_client=http,
                max_retries=0,
            )
            yield generator, requests, collector.events
    finally:
        logger.removeHandler(collector)
        logger.setLevel(level)
