"""A failed optional introduction must not queue a manual creation fallback."""

import json

import pytest

from src.ai.generator import EventGenerator
from src.game.character_creation import CharacterCreator
from src.game.round.character_introduction import CharacterIntroductionService
from src.game.state import PlayerState
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("mode", ["auto", "manual"])
@pytest.mark.parametrize("case", ["refused", "last-refused", "exhausted", "invalid", "repaired"])
def test_manual_placeholders_are_never_queued_as_generated_people(
    endpoint: Endpoint, language, mode, case
):
    gen = EventGenerator(api_key="test-only", quality_level="expert", use_cache=False)
    gen.ai_client.require_openai_client().close()
    gen.ai_client.client = endpoint.client.require_openai_client()
    creator = CharacterCreator(gen, language=language)
    state = PlayerState.from_dict(
        {"player_name": "Lin", "week": 2, "age": 25, "character_settings": {}}
    )
    service = CharacterIntroductionService(lambda: state, creator)

    # A genuine answer can use exactly the same label as a fallback.
    name = "人物1" if language == "zh" else "Person1"
    role = "邻居" if language == "zh" else "neighbor"
    valid = Reply(text=json.dumps({"name": name, "role": role, "relationship": role}))
    invalid = Reply(text='{"name":"Lin"}')
    refused = Reply(429, "private-response", should_retry="false")
    busy = Reply(503, "private-response", retry_ms=2)
    plan = {
        "refused": [refused],
        "last-refused": [busy, busy, refused],
        "exhausted": [busy] * 3,
        "invalid": [invalid] * 3,
        "repaired": [invalid, valid],
    }[case]
    endpoint.replies.extend([*plan, valid])
    if mode == "manual":
        person = creator.generate_single_relationship_person("Lin", "", {}, [], 0, 1)
        assert person["name"] == name
        if case == "repaired":
            assert person["role"] == role
        else:
            assert person["role"] == ("朋友" if language == "zh" else "Friend")
            assert person["triggered_events"] == []
    else:
        person = service.maybe_generate_new_character(probability=1.0)
        queue = PlayerState.from_dict(state.to_dict()).pending_character_introductions
        if case == "repaired":
            assert person and person["name"] == name
            assert len(queue) == 1 and queue[0]["character_data"]["role"] == role
        else:
            assert person is None and not queue
    assert len(endpoint.requests) == len(plan)
