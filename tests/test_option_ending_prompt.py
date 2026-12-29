"""Request contracts from two synthetic model observations. No action-matching heuristic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.ai.models import GameEvent
from tests import test_generation_prompt_http_contracts as http

pytestmark = pytest.mark.unit
features = http._features
_CASES = json.loads((Path(__file__).parent / "fixtures/option_ending_cases.json").read_text())
_OPTIONS = [
    {"text": "请守门人辨认锁上的新划痕", "effects": {"mood": 2}, "likely_choice": True},
    {"text": "独自推门查看里面的情形", "effects": {"energy": -1}},
    {"text": "核对星图与门上的刻痕", "effects": {"knowledge": 2}},
]


def _check_ending_guidance(call: dict[str, Any], language: str) -> None:
    system, user = [message["content"] for message in call["messages"]]
    if language == "zh":
        phrases = ("人物和物件的状态", "仅被提议", "已完成的动作", "选项的第一步")
    else:
        phrases = ("people and objects", "proposal", "completed action", "first step")
    for phrase in phrases:
        assert (system + user).count(phrase) == 1
    assert "故事提到" not in system and "Story mentions" not in system


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize("case", _CASES, ids=["unfold-map", "weigh-down-map"])
def test_selection_options_are_anchored_to_the_complete_new_scene(case: dict[str, Any]) -> None:
    from scripts.model_smoke import _create_owned_fixture
    from src.database.singletons import get_game_db
    from src.game.daily_event_revision import rewrite_daily_event_atomically
    from src.game.game_loop import GameLoop

    user, game = _create_owned_fixture(language="zh", constraint_level="fast")
    state = http._state("zh")
    selected = _CASES[0]["original"]
    scene = (
        "风从门缝里钻出来，石阶边的几片落叶打着旋儿。林岚看见铜锁上多了两道新划痕。"
        "守门人举起灯，照着那处仍然发亮的缺口。\n\n"
        + selected
        + "她望着锁眼旁边的星形记号，守门人等着她的答复。"
    )
    assembled = scene.replace(selected, case["edited"])
    original = GameEvent(
        event_description=scene, options=_OPTIONS, story_date=state.timeline["current_date"]
    )
    db = get_game_db()
    state.current_event_data = original.model_dump()
    assert db.save_game_progress(game, state)
    replies = f"<replacement>{case['edited']}</replacement>", json.dumps({"options": _OPTIONS})
    with http._provider("fast", *replies) as (gen, requests):
        loop = GameLoop(language="zh", ai_generator=gen, quality_level="fast")
        try:
            loop.load_game(db.load_saved_game(game, user))
            loop.game_id = game
            event = rewrite_daily_event_atomically(
                loop,
                full_story=scene,
                segment_to_replace=selected,
                user_instruction="写她怎样用鹅卵石压住纸角。",
                language="zh",
                persist_callback=lambda new: db.save_game_progress(game, new),
            )
        finally:
            loop.shutdown()
    assert event.event_description == assembled and event.revision == 2
    saved = db.load_saved_game(game, user)
    assert saved and saved["current_event_data"] == event.model_dump()
    rewrite, options = requests
    assert "<replacement>" in rewrite["messages"][-1]["content"]
    prompt = options["messages"][-1]["content"]
    assert prompt.count(assembled) == 1 and selected not in prompt
    assert case["repeated_option"] not in prompt
    assert event.options[case["option_number"] - 1].text == _OPTIONS[case["option_number"] - 1]["text"]
    _check_ending_guidance(options, "zh")


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("entry", ["daily", "scheduled"])
def test_daily_and_scheduled_requests_share_the_same_ending_contract(
    entry: str, language: str
) -> None:
    state = http._state(language)
    body = http._PROSE[language]
    if entry == "daily":
        body = (" " if language == "en" else "").join([body] * 20)
    choices = json.loads(http._event(language))
    choices["options"][0]["likely_choice"] = True
    replies = [json.dumps(choices)] if entry == "scheduled" else [body, json.dumps(choices)]
    with http._provider("fast", *replies) as (gen, requests):
        if entry == "scheduled":
            assert http._scheduled(gen, state, language, []) == body
        else:
            event = gen.generate_round_event(state.to_dict(), language, 0, "", state.character_settings)
            assert event.event_description == body
            assert requests[-1]["messages"][-1]["content"].count(body) == 1
    assert len(requests) == len(replies)
    _check_ending_guidance(requests[-1], language)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [False, True])
def test_standalone_option_example_matches_three_requested_choices(language: str, daily: bool) -> None:
    state = http._state(language)
    data = state.to_dict() if daily else {"player_name": state.player_name}
    choices = json.loads(http._event(language))
    choices["options"][0]["likely_choice"] = True
    with http._provider("fast", json.dumps(choices)) as (gen, requests):
        gen.generate_options_only(http._PROSE[language], data, state.character_settings, language)
    (request,) = requests
    prompt = request["messages"][-1]["content"]
    start = "仅返回有效的JSON格式：" if language == "zh" else "Return ONLY valid JSON:"
    example, _ = json.JSONDecoder().raw_decode(prompt.split(start, 1)[-1].lstrip())
    options = example["options"]
    assert len(options) == 3 and sum(option["likely_choice"] for option in options) == 1
    assert all({"energy", "mood", "knowledge"} <= option["effects"].keys() for option in options)
    assert all(("transition_text" in option) == daily for option in options)
    assert prompt.count("恰好3个" if language == "zh" else "exactly 3 options") == 1
    _check_ending_guidance(request, language)
