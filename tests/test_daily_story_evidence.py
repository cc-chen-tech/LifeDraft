"""The next playable action is not a world fact or a completed scene."""

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from config.feature_flags import set_feature
from config.prompts import get_narrative_compression_prompt, get_world_extraction_prompt
from src.ai.summary_generator import SummaryGenerator
from src.services.entity_recognition_history import build_entity_recognition_history
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _features():
    with round_settings():
        yield


def _sample(lang):
    if lang == "zh":
        return "师父把账本留给学徒，钥匙仍在自己手上。", "明早把钥匙交给林宁"
    return "The apprentice kept the ledger. The master kept the keys.", "Give the keys to Avery at dawn"


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("enabled", [False, True])
def test_the_choice_is_still_pending_at_both_extraction_boundaries(language, enabled):
    text, action = _sample(language)
    set_feature("daily_story_evidence", enabled)
    prompts = [
        get_narrative_compression_prompt(text, action, language, [
            {"storyline_id": "lease", "description": "shop lease", "importance": "high"},
        ]),
        get_world_extraction_prompt(text, action, language, [], []),
    ]
    assert "storyline_id=lease" in prompts[0]
    assert all(text in s for s in prompts)
    assert all((action not in s) is enabled for s in prompts)
    old_rule = '自然地想"然后呢？"' if language == "zh" else 'naturally think "What happens next?"'
    assert (old_rule not in prompts[0]) is enabled
    if enabled:
        assert ("同一个问题" if language == "zh" else "same question") in prompts[0]
        assert ("正文" if language == "zh" else "prose") in prompts[1]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("evidence_is_in_story", [False, True])
def test_daily_extraction_sdk_limits_and_landmark_sources(enabled, evidence_is_in_story):
    story, choice = _sample("zh")
    set_feature("daily_story_evidence", enabled)
    if evidence_is_in_story:
        story += "他答应母亲：“" + choice + "。”"
    reply = {
        "summary": "师父把账本交给学徒保管，却没有让他拿走铺门钥匙。两人当众点清本月的收入，约好月底再来核对，铺子里的账目从此要由学徒亲自记在册上。学徒把账本收好，独自走出了门。",
        "storyline_updates": [],
        "event_concluded": True,
        "narrative_memory": {"landmark": {"kind": "promise", "evidence": choice}},
    }
    with round_transport(json.dumps(reply), '{"commitment_updates": []}') as (_, args, _, requests, _):
        g = SummaryGenerator(args["option_generator"].client)
        changes = g.compress_narrative(story, choice, "zh")
        world = g.extract_world_updates(story, choice, "zh")
        assert len(requests) == 2 and not world.get("extraction_failed")
        assert changes["summary"] == reply["summary"]
        has_quote = evidence_is_in_story or not enabled
        assert bool(changes.get("narrative_memory", {}).get("landmark")) is has_quote
        for request in requests:
            assert request["max_tokens"] == 4096
            assert request.get("thinking") == ({"type": "disabled"} if enabled else None)
            visible = request["messages"][1]["content"]
            assert visible.count(choice) == int(evidence_is_in_story) + int(not enabled)


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("enabled", [False, True])
def test_entity_recognition_keeps_real_story_but_not_a_future_visit(enabled, daily):
    set_feature("daily_story_evidence", enabled)
    body, action = _sample("zh")
    record = {"event_id": "shop", "day_index": 0, "event_description": body,
              "choice": action, "story_continuation": "他还没有回来。"}
    state = SimpleNamespace(day_history=[record] if daily else [], round_history=[record])
    before = deepcopy(record)
    projected, = build_entity_recognition_history(state)
    assert projected["event_description"] == body
    assert projected["story_continuation"] == before["story_continuation"]
    assert (action not in str(projected)) is (daily and enabled)
    assert record == before
