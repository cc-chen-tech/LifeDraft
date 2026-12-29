"""Life-summary retries share one time and provider-call budget per evidence window."""

import json

import pytest

from config.settings import settings
from src.ai.generator import EventGenerator
from src.services.life_summary import LifeSummaryJob
from src.services.life_summary_parts import Evidence
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "case",
    [
        "refused",
        "hard",
        "deferred",
        "exhausted",
        "transient",
        "dropped",
        "corrected",
        "unverified",
        "one-shot",
        "one-shot-cut",
        "cut",
        "cut-refused",
        "cut-unverified",
        "twice-cut",
        "stale",
    ],
)
def test_life_summary_never_reopens_a_used_provider_window(endpoint: Endpoint, case: str) -> None:
    generator = EventGenerator(api_key="test-only", quality_level="expert", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    job = LifeSummaryJob(1, None, 1, "fixture", 1)
    summary = "林岚收到了老友的来信。"
    part = Evidence(1, 1, summary)
    marker = "internal-provider-detail"
    attempts = 1 if case.startswith("one-shot") else 2
    good = Reply(text=summary)
    invalid = Reply(text="林岚收到了999999封信。")
    cut = Reply(text="林岚收到了", finish="length")
    refused = Reply(429, marker, should_retry="false")
    temporary = Reply(503, marker, retry_ms=120)
    deferred = Reply(429, marker, retry_ms=int((settings.LIFE_SUMMARY_TIMEOUT_SECONDS + 1) * 1000))
    plan = {
        "refused": [refused],
        "hard": [Reply(401, marker)],
        "deferred": [deferred],
        "exhausted": [temporary, temporary],
        "transient": [temporary, good],
        "dropped": [Reply(0), good],
        "corrected": [invalid, good],
        "unverified": [invalid, invalid],
        "one-shot": [temporary],
        "one-shot-cut": [cut],
        "cut": [cut, Reply(text="老友的来信。")],
        "cut-refused": [cut, refused],
        "cut-unverified": [cut, Reply(text="999999封信。")],
        "twice-cut": [cut, Reply(text="老友的", finish="length")],
        "stale": [temporary],
    }[case]
    endpoint.replies.extend([*plan, good, good])

    def current() -> bool:
        return case != "stale" or not endpoint.requests

    result = job.generate_part(generator, part, True, attempts, current)
    sent = [event for event in endpoint.events if event["phase"] == "provider"]
    assert len(sent) == len(endpoint.requests) == len(plan)
    assert marker not in json.dumps([endpoint.requests, endpoint.events, result])
    if case in ("transient", "dropped", "corrected", "cut"):
        assert result is not None and result[1] == summary
    else:
        assert result is None
    if case in ("transient", "exhausted", "dropped"):
        first, second = endpoint.requests
        assert second["received"] - first["received"] >= 0.10
        assert float(second["read_timeout"]) < float(first["read_timeout"]) - 0.08


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_summary_failure_preserves_the_legacy_fallback_only(
    endpoint: Endpoint, legacy: bool
) -> None:
    generator = EventGenerator(api_key="test-only", quality_level="expert", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    job = LifeSummaryJob(1, None, 1, "fixture", 1)
    story = "林岚收到了老友的来信。"
    part = Evidence(1, 1, story)
    # A second response would turn a terminal failure into apparent success.
    endpoint.replies.extend([Reply(429, should_retry="false"), Reply(text=story)])
    await job.run(
        generator,
        [{"week": 0, "story_text": story, "choice_text": ""}],
        [part],
        lambda: True,
        legacy=legacy,
    )
    assert len(endpoint.requests) == 1
    assert not job.checkpoints
    if legacy:
        assert job.fallback and job.result and story in job.result["summary_text"]
    else:
        assert not job.fallback and job.result is None and job.status == "failed"
