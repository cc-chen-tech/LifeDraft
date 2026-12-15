"""Keep both ends of a daily reunion grounded in the resolved world."""

import json

import pytest

from config.prompts.story_prompts import (
    build_daily_story_mode_constraint,
    get_round_event_prompt,
    get_story_only_prompt,
)
from scripts.evaluate_daily_novel import initial_state
from src.ai.consistency_validator import ConsistencyValidator
from src.game.world_model import LocationInfo, WorldModel

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("mode", ["traveling", "travel"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_reunion_uses_known_route_without_asserting_arrival(mode, lang):
    player = initial_state()
    world = WorldModel.from_player_state(player)
    world.character_locations = {
        "陈澄": LocationInfo("回镇的班车上", travel_mode=mode),
        "周芸": LocationInfo("镇街上（返回住处）", travel_mode="visiting"),
    }
    raw = world.build_constraints_text(lang)
    marker = "旅途中（回镇的班车上）" if lang == "zh" else "traveling (回镇的班车上)"
    assert marker in raw
    for build, args in ((get_round_event_prompt, (0, "")), (get_story_only_prompt, ())):
        prompt = build(
            player.to_prompt_context(),
            lang,
            *args,
            character_settings=player.character_settings,
            world_model=world,
        )
        # The full list is in the middle. The short reminders bracket the prompt.
        assert prompt.count("回镇的班车上") == 3
        assert prompt.count("镇街上（返回住处）") == 3
        assert ("逐人交代" if lang == "zh" else "each traveler") in prompt
    assert world.character_locations["陈澄"].travel_mode == mode


def test_stale_projection_and_unrelated_cast_cannot_become_location_reminders():
    world = WorldModel()
    world.soft_context = "陈澄仍在旧车站"
    world.character_locations = {"陌生人": LocationInfo("旧车站")}
    assert not world.build_location_reminder("陈澄", "zh")
    world.character_locations = {"陈澄": LocationInfo("旅途中", travel_mode="traveling")}
    reminder = world.build_location_reminder("陈澄", "zh")
    assert "旧车站" not in reminder
    assert reminder.count("旅途中") == 1


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_repair_requires_individual_arrivals_or_remote_contact(lang):
    response = json.dumps(
        {
            "issues": [
                {
                    "dimension": "geographic",
                    "severity": "CRITICAL",
                    "description": "未交代两人如何到家",
                    "evidence": "他们在院子里吃饭。",
                }
            ]
        }
    )
    result = ConsistencyValidator(None)._parse_validation_response(response, lang)
    assert not result.passed
    assert ("逐人交代" if lang == "zh" else "each traveler") in result.fix_instructions
    assert ("远程" if lang == "zh" else "remote") in result.fix_instructions


def test_daily_choice_is_an_action_not_first_person_prose():
    ctx = initial_state().to_prompt_context()
    ctx["day_history"] = [{"choice": "瞒着母亲我买票的事"}]
    text = build_daily_story_mode_constraint(ctx, {}, "zh")
    assert "瞒着母亲我买票的事" in text
    assert "第三人称" in text and "成对引号" in text


@pytest.mark.parametrize("selected", [0, 1])
def test_reloaded_projection_only_grounds_the_chosen_arrival(selected):
    from config.feature_flags import reset_features, set_feature
    from scripts.evaluate_daily_novel import fixture
    from src.game.round.daily_choice_processor import project_daily_choice
    from src.game.state import PlayerState
    from src.game.world_projection_resolver import resolve_world_context
    from src.game.world_projection_state import apply_world_projection_patch

    event = fixture()[0]
    event.event_description = "陈澄坐在回镇的班车上。周芸走在镇街上，正往家赶。"
    event.options[0].text = "继续坐车"
    event.options[1].text = "陈澄下车走进周家院子，周芸从镇街拐进院门。"
    routes = {"陈澄": "回镇的班车上", "周芸": "镇街上（返回住处）"}
    patch = {
        "event_id": event.event_id,
        "revision": 1,
        "day_index": 0,
        "status": "ready",
        "source_hash": "test-arrivals",
        "story_patch_json": {
            "location_updates": [
                {"character": name, "action": "move", "mode": "traveling", "to": place}
                for name, place in routes.items()
            ]
        },
        "option_patches_json": {
            "0": {},
            "1": {
                "location_updates": [
                    {"character": name, "action": "confirm", "mode": mode, "location": "周家院子"}
                    for name, mode in (("陈澄", "visiting"), ("周芸", "resident"))
                ]
            },
        },
    }
    set_feature("daily_world_projection_v1", True)
    try:
        state = project_daily_choice(initial_state(), event, option_index=selected).state
        assert apply_world_projection_patch(state, patch, option_index=selected)
        restored = PlayerState.model_validate_json(state.model_dump_json())
        resolved = resolve_world_context(restored)
        world = resolved.hard_world_model
        reminder = world.build_location_reminder("陈澄", "zh")
        assert reminder.count("周家院子") == 2 * selected
        for place in routes.values():
            assert (place in reminder) == (selected == 0)
        prompt = get_round_event_prompt(
            restored.to_prompt_context(),
            "zh",
            0,
            "",
            restored.character_settings,
            world_model=world,
        )
        assert reminder and reminder in prompt
    finally:
        reset_features()
