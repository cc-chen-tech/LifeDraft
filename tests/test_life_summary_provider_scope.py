"""A life-summary request may become stale inside an SDK call or its provider queue."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest

from src.ai.generator import EventGenerator
from src.services.life_summary import LifeSummaryJob
from src.services.life_summary_parts import Evidence
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


def generator_for(endpoint: Endpoint) -> EventGenerator:
    generator = EventGenerator(api_key="test-only", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    return generator


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("state", ["stale", "invalidated", "valid", "legacy"])
async def test_summary_rechecks_source_before_a_cut_completion(endpoint: Endpoint, language, state):
    generator = generator_for(endpoint)
    head, tail = (
        ("林岚收到", "了老友的来信。")
        if language == "zh"
        else ("Lin received", " a letter from an old friend.")
    )
    text = head + tail
    job = LifeSummaryJob(1, None, 1, "test", 1)
    endpoint.replies.extend([Reply(text=head, finish="length"), Reply(text=tail)])

    def current():
        return state != "stale" and (state != "invalidated" or not endpoint.requests)

    await job.run(
        generator,
        [{"week": 0, "story_text": text}],
        [Evidence(1, 1, text)],
        current,
        legacy=state == "legacy",
        language=language,
    )
    expected = {"stale": 0, "invalidated": 1, "valid": 2, "legacy": 1}[state]
    sent = [event for event in endpoint.events if event["phase"] == "provider"]
    assert len(endpoint.requests) == len(sent) == expected
    if state == "valid":
        assert job.result and job.result["summary_text"] == text and not job.fallback
    elif state == "legacy":
        assert job.result and job.fallback and not job.checkpoints
    else:
        assert not job.result and not job.checkpoints and job.status == "failed"


def test_source_can_change_while_waiting_for_a_provider_slot(endpoint: Endpoint):
    generator = generator_for(endpoint)
    text = "林岚收到了老友的来信。"
    part = Evidence(1, 1, text)
    job = LifeSummaryJob(1, None, 1, "queued", 1)
    endpoint.replies.append(Reply(text=text))
    slots = generator.ai_client._semaphore
    held = 0
    started, stale = Event(), Event()

    def current():
        valid = not stale.is_set()
        started.set()
        return valid

    with ThreadPoolExecutor(max_workers=1) as worker:
        while slots.acquire(blocking=False):
            held += 1
        try:
            waiting = worker.submit(job.generate_part, generator, part, True, 2, current)
            assert started.wait(3)
            stale.set()
        finally:
            for _ in range(held):
                slots.release()
        assert waiting.result(timeout=3) is None
    assert not endpoint.requests and not endpoint.events


def test_stale_summary_does_not_cancel_another_using_the_same_client(endpoint: Endpoint):
    generator = generator_for(endpoint)
    first = LifeSummaryJob(1, None, 1, "old", 1)
    second = LifeSummaryJob(2, None, 1, "new", 1)
    old = Evidence(1, 1, "林岚收到了老友的来信。")
    current = Evidence(1, 1, "李明把信放进了抽屉。")
    endpoint.replies.extend(
        [
            Reply(text="林岚收到了", finish="length", delay_headers=0.15),
            Reply(text=current.text),
            Reply(text="老友的来信。"),
        ]
    )
    with ThreadPoolExecutor(max_workers=1) as worker:
        waiting = worker.submit(
            first.generate_part, generator, old, True, 2, lambda: not endpoint.requests
        )
        until = time.monotonic() + 3
        while not endpoint.requests and not waiting.done() and time.monotonic() < until:
            time.sleep(0.002)
        assert endpoint.requests
        result = second.generate_part(generator, current, True, 2, lambda: True)
        assert result and result[1] == current.text
        assert waiting.result(timeout=3) is None
    assert len(endpoint.requests) == len(endpoint.events) == 2
