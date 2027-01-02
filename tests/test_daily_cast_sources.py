"""Scores from a collected card do not establish a second cast member."""
import json
from copy import deepcopy

import pytest

from config.feature_flags import set_feature
from config.prompts.story_prompts import (
    get_event_generation_prompt,
    get_options_only_prompt,
    get_round_event_prompt,
    get_story_only_prompt,
)
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit
_PEOPLE = [{"name": "周谨", "role": "同窗", "description": "周谨字远之。"}]
_SETTINGS = {
    "relationships": {"key_people": _PEOPLE},
    "family": {"family_members": [{"name": "林婉", "role": "姐姐"}]},
}
_SCORES = {"周谨": 0, "林婉": 83, "远之": 77, "远之忽然": 50, "荷花巷": 50, "林岚": 91}


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("legacy", [False, True])
def test_only_the_declared_cast_can_supply_scores_to_a_preset_daily_story(language, legacy):
    settings = deepcopy(_SETTINGS)
    if legacy:
        settings["relationships"] = deepcopy(_PEOPLE)
    state = {
        "timeline": build_daily_timeline(start_date="2026-01-01", day_index=5),
        "player_name": "林岚", "relationships": dict(_SCORES),
    }
    before = deepcopy((state, settings))
    with round_settings():
        set_feature("daily_choice_payoff", True)
        prompts = [
            get_round_event_prompt(state, language, 0, "", settings),
            get_story_only_prompt(state, language, character_settings=settings),
            get_event_generation_prompt(state, language, character_settings=settings),
        ]
        menu = get_options_only_prompt("旧友登门。", state, settings, language)
    for prompt in prompts:
        assert "周谨(0)" in prompt and "林婉(83)" in prompt
        assert "远之(77)" not in prompt and "林岚(91)" not in prompt
        assert "远之忽然" not in prompt and "荷花巷" not in prompt
    assert "周谨" in menu and "林婉" in menu and "荷花巷" not in menu
    assert "远之忽然" not in menu and "远之" not in menu
    assert "周谨字远之" in prompts[0]
    assert (state, settings) == before


@pytest.mark.parametrize("daily,payoff,preset", [(False, True, True), (True, False, True), (True, True, False)])
def test_open_cast_and_legacy_relationship_inputs_remain_available(daily, payoff, preset):
    settings = deepcopy(_SETTINGS) if preset else {"family": _SETTINGS["family"]}
    state = {"player_name": "林岚", "relationships": {"同事陈远": 0}}
    if daily:
        state["timeline"] = build_daily_timeline(start_date="2026-01-01", day_index=1)
    with round_settings():
        set_feature("daily_choice_payoff", payoff)
        assert "同事陈远(0)" in get_round_event_prompt(state, "zh", 0, "", settings)
        assert "同事陈远" in get_options_only_prompt("旧友登门。", state, settings, "zh")


def test_accepted_prose_and_effects_still_reach_the_model_without_turning_a_score_into_a_person():
    story = "林岚到店里时，周谨正要关门。她把姐姐的收据递给他，周谨拿出当年的寄修单。"
    options = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, text in enumerate(("请周谨当面核对签名", "把寄修单送回家", "留下等姐姐来认领"))
    ]}, ensure_ascii=False)
    with round_settings(), round_transport(story, options, quality="fast") as session:
        generate, args, _, requests, chunks = session
        set_feature("daily_choice_payoff", True)
        args["character_settings"].update(deepcopy(_SETTINGS))
        state = args["player_state"]
        state["relationships"] = dict(_SCORES)
        state["day_history"] = [dict(
            day_index=0, choice="把收据交还周谨", event_description="周谨站在荷花巷的店门口。",
            effects_applied={"relationships": {"周谨": -1}},
        )]
        expected = deepcopy(state)
        event = generate(**args)
    assert state == expected and chunks == [event.event_description]
    writer, menu = [r["messages"][1]["content"] for r in requests]
    assert "荷花巷" in writer and "周谨(0)" in writer and "周谨" in menu
    assert "荷花巷(50)" not in writer and "荷花巷" not in menu
    assert all("远之忽然" not in prompt for prompt in (writer, menu))


def test_legacy_cast_resolves_a_role_effect_without_overwriting_other_scores():
    from src.ai.models import EventOption
    from src.ai.option_generator import OptionGenerator

    settings = {"relationships": deepcopy(_PEOPLE)}
    option = EventOption(text="去问同窗", effects={"relationships": {"同窗": 3, "邻居": -2}})
    OptionGenerator.normalize_option_relationships([option], settings)
    assert option.effects["relationships"] == {"周谨": 3, "邻居": -2}
    assert settings["relationships"] == _PEOPLE


def test_damaged_score_table_still_fails_before_writing():
    with round_settings():
        set_feature("daily_choice_payoff", True)
        state = {"timeline": {"version": 2}, "relationships": []}
        with pytest.raises(TypeError, match="relationships"):
            get_options_only_prompt("旧友登门。", state, _SETTINGS, "zh")
