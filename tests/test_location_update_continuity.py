"""A confirmed position, a route and an intended destination are different facts."""

import pytest

from config.prompts.summary_prompts import (
    get_combined_choice_postprocess_prompt,
    get_story_compression_prompt,
)
from config.prompts.world_prompts import (
    get_daily_world_projection_prompt,
    get_world_extraction_prompt,
)
from src.game.state import PlayerState
from src.game.world_model_updater import WorldModelUpdater
from src.game.world_projection_state import apply_world_projection_patch

pytestmark = [pytest.mark.unit]


def _update(state, **fields):
    WorldModelUpdater.process_location_updates(state, [{"character": "陈澄", **fields}])
    return state.world_model_data["character_locations"]["陈澄"]


def test_arrival_replaces_in_transit_mode_region_and_old_route():
    state = PlayerState(week=1)
    _update(state, action="move", mode="traveling", **{"from": "县城", "to": "镇街上"})
    state.week = 2
    arrived = _update(state, action="confirm", location="周家院子", to="旧目的地")
    assert arrived["location"] == "周家院子"
    assert arrived["region"] == "周家"
    assert arrived["since_week"] == 2
    assert arrived["travel_mode"] == "visiting"
    assert "from" not in arrived


def test_confirmation_does_not_make_a_visitor_a_resident_or_reset_since_week():
    state = PlayerState(week=2)
    _update(state, action="move", to="杭州车站", location="上海", mode="visiting")
    state.week = 4
    same = _update(state, action="confirm", to="杭州车站")
    assert same["location"] == "杭州车站"
    assert same["travel_mode"] == "visiting"
    assert same["since_week"] == 2
    changed = _update(state, action="confirm", to="苏州旅馆")
    assert (changed["region"], changed["travel_mode"]) == ("苏州", "visiting")
    assert changed["since_week"] == 4
    resident = _update(state, action="confirm", location="苏州新家", mode="resident")
    assert resident["travel_mode"] == "resident"


@pytest.mark.parametrize("action", ["move", "confirm"])
def test_current_route_wins_over_unreached_destination(action):
    state = PlayerState(week=1)
    transit = _update(
        state, action=action, location="镇街上（返回住处）", to="家里", mode="traveling"
    )
    assert transit["location"] == "镇街上（返回住处）"
    assert transit["travel_mode"] == "traveling"
    # Legacy confirmations may include only a destination, without arrival evidence.
    still_away = _update(state, action="confirm", to="家里")
    assert still_away == transit
    arrived = _update(state, action="confirm", to="家里", mode="resident")
    assert (arrived["location"], arrived["travel_mode"]) == ("家里", "resident")


def test_malformed_updates_do_not_replace_last_known_position():
    state = PlayerState(week=1)
    before = dict(_update(state, action="move", to="山路", mode="traveling"))
    WorldModelUpdater.process_location_updates(
        state,
        [
            None,
            "家里",
            {"character": "陈澄", "location": "家里"},
            {"character": "陈澄", "action": "confirm", "location": "  "},
            {"character": "陈澄", "action": "move", "to": ["家里"]},
            {"character": "陈澄", "action": "plan", "to": "家里"},
            {"character": "陈澄", "action": "confirm", "location": "家里", "mode": ["resident"]},
            {
                "character": "陈澄",
                "action": "move",
                "to": "家里",
                "mode": "resident/visiting/traveling",
            },
        ],
    )
    assert state.world_model_data["character_locations"] == {"陈澄": before}


def test_explicit_arrival_ends_transit_even_when_the_place_string_is_unchanged():
    state = PlayerState(week=1)
    _update(state, action="move", to="杭州", mode="traveling")
    state.week = 2
    assert _update(state, action="confirm", location="杭州")["travel_mode"] == "traveling"
    arrived = _update(state, action="confirm", location="杭州", mode="visiting")
    assert arrived["travel_mode"] == "visiting"
    assert arrived["since_week"] == 2


@pytest.mark.parametrize("selected", [0, 1])
def test_daily_projection_applies_only_selected_arrival(selected):
    state = PlayerState()
    transit = {"character": "周芸", "action": "move", "to": "镇街上", "mode": "traveling"}
    home = {"character": "周芸", "action": "confirm", "to": "院子", "mode": "resident"}
    projection = {
        "event_id": "street",
        "day_index": 0,
        "revision": 1,
        "source_hash": "same-source",
        "status": "ready",
        "story_patch_json": {"location_updates": [transit]},
        "option_patches_json": {"0": {}, "1": {"location_updates": [home]}},
    }
    assert apply_world_projection_patch(state, projection, option_index=selected)
    (record,) = state.world_projection_state["world"]["location_updates"]
    expected = ("院子", "resident") if selected else ("镇街上", "traveling")
    assert (record["location"], record["travel_mode"]) == expected
    assert record["source"]["event_id"] == "street"


@pytest.mark.parametrize("language", ["zh", "en"])
def test_daily_and_legacy_prompts_agree_on_current_place_and_transit(language):
    for prompt in (
        get_daily_world_projection_prompt("旅途中", [], language),
        get_world_extraction_prompt("旅途中", "继续前行", language),
        get_combined_choice_postprocess_prompt("旅途中", "继续前行", language),
        get_story_compression_prompt("旅途中", "继续前行", language),
    ):
        assert "location_updates" in prompt
        assert "resident/visiting/traveling" not in prompt
        assert all(word in prompt for word in ("confirm", "location", "move", "to", "traveling"))
        assert ("目的地" if language == "zh" else "destination") in prompt
