"""Use the production client to separate content correction from transport retries."""

import json

import pytest

from src.ai.summary_generator import SummaryGenerator
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "operation",
    [
        "compress_story",
        "compress_narrative",
        "extract_world_updates",
        "compress_and_extract",
        "generate_weekly_summary",
    ],
)
@pytest.mark.parametrize(
    "case",
    [
        "refused",
        "hard",
        "deferred",
        "exhausted",
        "cut-refused",
        "transient",
        "corrected",
        "invalid",
        "repair-refused",
    ],
)
def test_summary_content_repair_stops_on_provider_errors(
    endpoint: Endpoint, operation: str, case: str
) -> None:
    generator = SummaryGenerator(endpoint.client)
    story = "林岚翻开账簿，逐项核对收据。她终于在柜台下找到了那张遗失的小票。"
    choice = "核对订单"
    summary = "林岚找回小票并核对了收据。"
    facts = [{"fact": "小票在柜台下"}]
    good = Reply(
        text=json.dumps({"summary": summary, "fact_updates": facts, "bonus_effects": {"mood": 2}})
    )
    # Even valid JSON can fail a hard content rule. A placeholder must not earn a bonus.
    invalid = Reply(
        text=json.dumps(
            {"summary": "暂无总结内容。", "fact_updates": [False], "bonus_effects": {"energy": 9}}
        )
    )
    marker = "provider-private-detail"
    temporary = Reply(503, marker, retry_ms=2)
    refused = Reply(429, marker, should_retry="false")
    plan = {
        "refused": [refused],
        "hard": [Reply(401, marker)],
        "deferred": [Reply(429, marker, retry_ms=90000)],
        "exhausted": [temporary] * 3,
        "cut-refused": [Reply(text=good.text[:5], finish="length"), refused],
        "transient": [temporary, good],
        "corrected": [invalid, good],
        "invalid": [invalid, invalid],
        "repair-refused": [invalid, refused],
    }[case]
    endpoint.replies.extend([*plan, good])
    if operation == "generate_weekly_summary":
        records = [
            {
                "round": 1,
                "story": story,
                "choice": choice,
                "story_text": story,
                "choice_text": choice,
            }
        ]
        result = generator.generate_weekly_summary(records, {}, "zh")
    else:
        result = getattr(generator, operation)(story, choice, "zh")
    attempts = [event for event in endpoint.events if event["phase"] == "provider"]
    assert len(endpoint.requests) == len(attempts) == len(plan)
    assert marker not in json.dumps([endpoint.requests, endpoint.events, result])
    if case == "corrected":
        assert endpoint.requests[1]["messages"] != endpoint.requests[0]["messages"]
    if operation == "generate_weekly_summary":
        assert result["bonus_effects"] == ({"mood": 2} if plan[-1] is good else {})
        assert result["summary"] == (summary if plan[-1] is good else "本周平静地度过了。")
    elif operation == "extract_world_updates":
        assert result["fact_updates"] == (facts if plan[-1] is good else [])
        assert bool(result.get("extraction_failed")) == (plan[-1] is not good)
    else:
        assert result["summary"] == (summary if plan[-1] is good else story)
        if operation == "compress_narrative":
            assert bool(result.get("extraction_failed")) == (plan[-1] is not good)
