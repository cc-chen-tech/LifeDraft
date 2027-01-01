"""The daily recommendation feeds prefetch, so it must follow the actual choices."""

import json
from pathlib import Path

import pytest

from src.ai.models import EventOption
from src.ai.option_generator import OptionGenerator
from src.ai.round_options import RoundOptionRecovery
from src.game.daily_timeline import build_daily_timeline
from src.game.daily_transition import prepare_daily_option_transitions
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit

_STORY = (Path(__file__).parent / "fixtures/reading_room.txt").read_text().strip()
_ACTIONS = ("带着借阅簿去码头找人核对签名", "把底片交还给等候多时的船长")
_STATE = {"timeline": build_daily_timeline(start_date="2026-08-12", day_index=6)}


def _choices(*texts):
    return [EventOption(text=text, effects={"mood": i + 1}) for i, text in enumerate(texts)]


@pytest.mark.parametrize("protected", [True, False])
@pytest.mark.parametrize("vision,expected", [("", 0), ("观察局势变化", 0), ("交还船长底片", 1)])
def test_incomplete_model_menu_survives_repair_without_promoting_a_filler(monkeypatch, protected, vision, expected):
    monkeypatch.setenv("ENABLE_PROTECT_NARRATIVE_CANDIDATES", str(protected).lower())
    partial = json.dumps({"options": [o.model_dump() for o in _choices(*_ACTIONS)]}, ensure_ascii=False)
    with round_settings(), round_transport(
        _STORY, '{"issues":[],"should_retry":false}', partial, '{"options":[]}'
    ) as (generate, args, tracker, requests, chunks):
        args["player_state"]["life_vision"] = vision
        event = generate(**args)
    assert event.event_description == _STORY and chunks == [_STORY]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 2)
    assert len(requests) == 4
    assert len(event.options) == 3
    assert [o.text for o in event.options[:2]] == list(_ACTIONS)
    if protected:
        assert event.options[2].text == "先观察局势变化"
        assert event.delivery_notice and "1 个选项" in event.delivery_notice.reason
    assert [i for i, o in enumerate(event.options) if o.likely_choice] == [expected]
    again = prepare_daily_option_transitions(event.options, args["player_state"])
    assert [o.model_dump() for o in again] == [o.model_dump() for o in event.options]


@pytest.mark.parametrize("language,vision,actions", [
    ("zh", "观察局势变化", _ACTIONS),
    ("en", "Observe how the situation changes", ("Compare signatures at the dock", "Return the negatives")),
])
@pytest.mark.parametrize("bad_slot", [0, 1, 2])
def test_local_display_replacements_do_not_inherit_a_rejected_recommendation(language, vision, actions, bad_slot):
    options = _choices(*actions)
    blocked = "按下保存游戏按钮" if language == "zh" else "Click the save game button"
    options.insert(bad_slot, EventOption(text=blocked, likely_choice=True, effects={"mood": 10}))
    recovery = RoundOptionRecovery(_STORY, language, None, [])
    menu = OptionGenerator._prepare_display_options(
        options, {**_STATE, "life_vision": vision}, language=language, recovery=recovery,
    )
    assert recovery.fallback_count == 1
    assert menu[bad_slot].text != blocked and not menu[bad_slot].likely_choice
    assert [o.text for o in menu if o.likely_choice] == [actions[0]]
    assert [o.effects for j, o in enumerate(menu) if j != bad_slot] == [{"mood": 1}, {"mood": 2}]


def test_missing_recommendation_ties_keep_source_order_instead_of_preferring_the_shortest_label():
    options = _choices(*_ACTIONS, "先等一等")
    menu = prepare_daily_option_transitions(options, _STATE)
    assert [o.text for o in menu if o.likely_choice] == [_ACTIONS[0]]
    assert not any(o.likely_choice for o in options)


def test_screened_surplus_stays_eligible_across_two_different_repairs():
    options = _choices("按下保存游戏按钮", _ACTIONS[1], "按下读档按钮")
    surplus = _choices(_ACTIONS[0])
    recovery = RoundOptionRecovery(_STORY, "zh", None, [])
    menu = OptionGenerator._prepare_display_options(
        options, {**_STATE, "life_vision": "核对签名，观察局势变化"},
        language="zh", recovery=recovery, screened=surplus,
    )
    assert recovery.fallback_count == 1
    assert [o.text for o in menu] == [*_ACTIONS, "先观察局势变化"]
    assert [o.likely_choice for o in menu] == [True, False, False]


def test_fully_local_menu_still_has_one_daily_recommendation_but_weekly_has_none():
    for state, expected in ((_STATE, 1), ({"timeline": {"version": 1}}, 0)):
        menu = OptionGenerator.complete_option_event(
            [], story_description=_STORY, player_state=state, language="zh",
        ).options
        assert len(menu) == 3 and sum(o.likely_choice for o in menu) == expected


@pytest.mark.parametrize("daily", [True, False])
def test_partial_scheduled_menu_uses_surviving_actions_after_history_filter(daily):
    state = {**(_STATE if daily else {}), "life_vision": "观察局势变化"}
    options = _choices(*_ACTIONS)
    options[0].likely_choice = True
    menu = OptionGenerator.complete_new_event_options(
        options, story_description="同行的几个人留在码头。", language="zh",
        decision_history=[{"choice": _ACTIONS[0]}], player_state=state,
    )
    prepared = prepare_daily_option_transitions(menu, state)
    assert len(prepared) == 3 and prepared[0].text == _ACTIONS[1]
    assert [o.text for o in prepared if o.likely_choice] == ([_ACTIONS[1]] if daily else [])
    assert [o.likely_choice for o in options] == [True, False]


def test_model_can_itself_recommend_an_unhurried_action():
    options = _choices("先观察局势变化", _ACTIONS[1])
    options[0].likely_choice = True
    menu = OptionGenerator.complete_option_event(
        options, story_description=_STORY, player_state={**_STATE, "life_vision": "船长"}, language="zh",
        recovery=RoundOptionRecovery(_STORY, "zh", None, []),
    ).options
    assert [o.text for o in menu if o.likely_choice] == ["先观察局势变化"]


def test_surplus_replaces_an_early_slot_without_becoming_first_in_source_order():
    actions = _choices("按下保存游戏按钮", *_ACTIONS, "请码头工人看照片")
    menu = OptionGenerator._prepare_display_options(
        actions[:3], _STATE, language="zh", recovery=RoundOptionRecovery(_STORY, "zh", None, []),
        screened=actions,
    )
    assert [o.text for o in menu] == [actions[-1].text, *_ACTIONS]
    assert [o.text for o in menu if o.likely_choice] == [_ACTIONS[0]]


@pytest.mark.parametrize("texts", [(), (*_ACTIONS, "问问被拍照的老人")])
def test_nonstandard_daily_menu_has_one_recommendation_even_without_later_metadata(texts):
    menu = OptionGenerator.complete_new_event_options(
        _choices(*texts), story_description=_STORY, language="zh", player_state=_STATE,
    )
    assert len(menu) == 3
    assert sum(o.likely_choice for o in menu) == 1


def test_menu_with_only_unusable_originals_recommends_an_available_replacement():
    action, = _choices("按下保存游戏按钮")
    action.likely_choice = True
    event = OptionGenerator.complete_option_event(
        [action], story_description=_STORY, player_state=_STATE, language="zh",
    )
    assert not event.options[0].likely_choice
    assert sum(o.likely_choice for o in event.options) == 1
