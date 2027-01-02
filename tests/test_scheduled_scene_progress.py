"""Scheduled days should change the next decision, even when a promise falls through."""

import json

import pytest

from config.feature_flags import reset_features, set_feature
from src.ai.generator import EventGenerator
from src.ai.models import EventOption, GameEvent
from src.ai.option_generator import OptionGenerator
from src.game.daily_timeline import build_daily_timeline
from src.game.daily_transition import prepare_daily_option_transitions
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.round.event_generator import RoundEventGenerator
from src.game.scheduled_events import ScheduledEvent
from src.game.state import PlayerState

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _daily_settings():
    set_feature("daily_world_projection_v1", True)
    set_feature("daily_choice_payoff", True)
    try:
        yield
    finally:
        reset_features()


def _render(state, language, quality="expert"):
    generator = RoundEventGenerator(
        player_state_getter=lambda: state,
        ai_generator=EventGenerator(use_cache=False, quality_level=quality),
        language_getter=lambda: language,
        character_introduction_service=None,
        summary_selector=None,
        relationship_service=None,
    )
    data = generator._prompt_context(state)
    return generator._build_scheduled_event_prompt(
        state.get_pending_scheduled_events(), data, data["character_settings"], language
    )


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_due_commitments_follow_the_actual_choice_without_prescribing_success(language, quality):
    zh = language == "zh"
    hero, guest = ("江淮", "林秋") if zh else ("Mara", "Theo")
    chosen = "带着原件去核对签名" if zh else "Bring the original to check the signature"
    declined = "烧掉那张收据" if zh else "Burn the receipt"
    due = "核对借据" if zh else "Check the loan receipt"
    other = "交还店门钥匙" if zh else "Return the shop key"
    state = PlayerState(
        player_name=hero,
        character_settings={"relationships": {"key_people": [{"name": guest}]}},
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-12-31", day_index=0),
        scheduled_events=[
            ScheduledEvent(
                description=text,
                parties=[guest if text == due else hero],
                scheduled_date=date,
                event_hint="UNPROVEN_RESULT",
            ).to_dict()
            for text, date in (
                (due, "2027-01-01"),
                (other, "2027-01-01"),
                ("FUTURE_PLAN", "2027-01-02"),
            )
        ],
        pending_storylines=[{"description": "PRIVATE_PLAN", "importance": "high", "overdue": True}],
    )
    event = GameEvent(
        story_date=state.timeline["current_date"],
        event_description="江淮找到一张收据。" if zh else "Mara found a receipt.",
        options=[
            EventOption(text=text, effects={"mood": 1}, likely_choice=i == 0)
            for i, text in enumerate((declined, chosen, "UNSELECTED_ACTION"))
        ],
    )
    state.current_event_data = event.model_dump()
    selection = project_daily_choice(state, event, option_index=1, language=language)
    today = PlayerState.from_dict(selection.state.to_dict())
    before = today.to_dict()
    prompt = _render(today, language, quality)
    assert today.to_dict() == before
    assert all(text in prompt for text in (chosen, due, other, guest, "2027-01-01"))
    assert ("承诺必须在本轮兑现" if zh else "must fulfill their previous commitment") not in prompt
    assert ("围绕兑现上述承诺" if zh else "center on fulfilling") not in prompt
    assert ("受阻或改期" if zh else "blocked or postponed") in prompt
    assert ("明天仍能做" if zh else "still possible tomorrow") in prompt
    assert ("明天执行时" if zh else "when carried out tomorrow") in prompt
    assert ("代价写进行动" if zh else "at stake") in prompt
    assert ("前提要写成条件" if zh else "premises conditional") in prompt
    assert ("今天约好的" if zh else "due today") in prompt
    assert ("下一步" if zh else "next step") in prompt
    assert ("尚未到期" if zh else "future commitments") in prompt
    for text in (declined, "UNSELECTED_ACTION", "FUTURE_PLAN", "PRIVATE_PLAN", "UNPROVEN_RESULT"):
        assert text not in prompt
    assert any(due in line and guest in line and hero not in line for line in prompt.splitlines())
    assert any(other in line and hero in line and guest not in line for line in prompt.splitlines())
    example, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"event_description"') :])
    options = OptionGenerator._parse_candidate_options(example["options"], daily_mode=True)
    assert len(options) == 3 and sum(option.likely_choice for option in options) == 1
    prepared = prepare_daily_option_transitions(options, today, language=language)
    assert all(option.transition_text for option in prepared)


@pytest.mark.parametrize("language", ["zh", "en"])
def test_due_opening_protects_the_cast_and_switch_rollback_preserves_weekly_prompt(language):
    zh = language == "zh"
    state = PlayerState(
        player_name="江淮" if zh else "Mara",
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2027-01-01", day_index=0),
        scheduled_events=[
            ScheduledEvent(
                description="归还旧书" if zh else "Return a book",
                parties=["旧署名" if zh else "Old signature"],
                scheduled_date="2027-01-01",
                scheduled_week=0,
                scheduled_round=0,
            ).to_dict()
        ],
    )
    weekly = PlayerState(scheduled_events=state.scheduled_events)
    original = _render(weekly, language)
    pilot = _render(state, language)
    assert ("首日人物开场" if zh else "First-Day Character Opening") in pilot
    assert ("名单外" if zh else "outside the cast") in pilot
    assert ("旧署名" if zh else "Old signature") in pilot
    assert ("下一项决定留给玩家" if zh else "next decision to the player") in pilot
    assert ("昨日选择：" if zh else "Previous choice:") not in pilot
    set_feature("daily_choice_payoff", False)
    assert _render(weekly, language) == original
    assert ("承诺必须在本轮兑现" if zh else "must fulfill their previous commitment") in _render(
        state, language
    )
