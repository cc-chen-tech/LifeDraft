"""Exercise character retries at the real SDK / loopback HTTP boundary."""

import json

import pytest

from src.ai.generator import EventGenerator
from src.game.character_creation import CharacterCreator
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("section", ["setting", "person"])
@pytest.mark.parametrize(
    "case",
    [
        "refused",
        "hard",
        "deferred",
        "exhausted",
        "cut-refused",
        "repair-refused",
        "invalid",
        "corrected",
        "transient",
        "connection",
        "token-limit",
    ],
)
def test_character_content_repair_respects_transport_stop(
    endpoint: Endpoint, section: str, case: str
) -> None:
    gen = EventGenerator(api_key="test-only", quality_level="expert", use_cache=False)
    gen.ai_client.require_openai_client().close()
    gen.ai_client.client = endpoint.client.require_openai_client()
    creator = CharacterCreator(gen, language="zh")
    marker = "internal-provider-detail"
    refused = Reply(429, marker, should_retry="false")
    temporary = Reply(503, marker, retry_ms=2)
    invalid = Reply(text="invalid")
    person = {"name": "王宇", "role": "邻居", "relationship": "帮忙收取来信"}
    good = Reply(text=json.dumps(person if section == "person" else {"age": 27}))
    plan = {
        "refused": [refused],
        "hard": [Reply(401, marker)],
        "deferred": [Reply(429, marker, retry_ms=90000)],
        "exhausted": [temporary] * 3,
        "cut-refused": [Reply(text=good.text[:5], finish="length"), refused],
        "repair-refused": [invalid, refused],
        "invalid": [invalid] * 3,
        "corrected": [invalid, good],
        "transient": [temporary, good],
        "connection": [Reply(0), good],
        "token-limit": [Reply(400, "Invalid max_tokens value"), good],
    }[case]
    # A valid reply after the last allowed attempt must remain unread.
    endpoint.replies.extend([*plan, good])
    args = ("林岚", "经营小店", {"era": {"year": 2025}})
    if section == "person":
        result = creator.generate_single_relationship_person(*args, [], 0, 1)
    else:
        result = creator.generate_setting("age", *args)
    sent = [event for event in endpoint.events if event["phase"] == "provider"]
    assert len(endpoint.requests) == len(sent) == len(plan)
    assert marker not in json.dumps([endpoint.events, endpoint.requests, result])
    if plan[-1] is good:
        if section == "person":
            assert (
                result["name"] == "王宇" and result["relationship_desc"] == person["relationship"]
            )
        else:
            assert result == {"age": 27, "birth_year": 1998}
    elif section == "person":
        assert result["name"] == "人物1" and result["role"] == "朋友"
        assert result["triggered_events"] == []
    else:
        assert result["_is_fallback"] is True and result["_error"]
    if case == "token-limit":
        assert [request["max_tokens"] for request in endpoint.requests] == [4096, 4000]
