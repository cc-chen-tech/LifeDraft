"""Exercise the daily generator and its real local gates with scripted replies."""

import json

import pytest

from src.ai.budgets import GenerationCallTracker, resolve_narrative_budget
from src.ai.option_generator import OptionGenerator
from src.ai.story_exceptions import StoryGenerationFailure
from src.ai.story_generator import StoryGenerator
from src.ai.system_prompts import get_system_prompt
from src.game.daily_timeline import build_daily_timeline
from src.game.state import PlayerState
from src.game.world_model import WorldModel

pytestmark = [pytest.mark.unit]

_SCENE = "林见微回到工作室，逐项核对当日的安排，并把每项分歧和疑问整理到笔记本上。"
_OLD = "林见微在学校与师生们一起核对教室借用名单，记录需要现场协调的全部事项。" * 24
_WRONG_ROLE = "苏晚晴作为小学副校长主持全校大会。" + _SCENE * 12
_RIGHT_ROLE = "摄影师苏晚晴继续与林见微推进纪录片拍摄。" + _SCENE * 12
_FIRST = _RIGHT_ROLE + _SCENE * 13
_FIXED = _FIRST.replace("工作室", "剪辑室")
_CONFLICT = json.dumps(
    {
        "should_retry": True,
        "issues": [
            {
                "dimension": "geographic",
                "severity": "CRITICAL",
                "description": "角色跨城瞬移",
                "fix_suggestion": "补充行程",
            }
        ],
    }
)


class ScriptedProvider:
    def __init__(self, drafts, verdicts=()):
        self.drafts = iter(drafts)
        self.verdicts = iter(verdicts)
        self.calls = []
        self.streamed = []

    def call(self, *, system_prompt, user_prompt, **kwargs):
        if system_prompt == get_system_prompt("consistency_validator", "zh"):
            self.calls.append(("validation", user_prompt))
            return next(self.verdicts)
        if system_prompt == get_system_prompt("option_generator", "zh"):
            self.calls.append(("option", user_prompt))
            return json.dumps(
                {
                    "options": [
                        {"text": "重新核对当天拍摄计划", "effects": {}, "likely_choice": True},
                        {"text": "联系摄影师讨论取景方案", "effects": {}},
                        {"text": "整理剪辑室的现有素材", "effects": {}},
                    ]
                }
            )
        self.calls.append(("prose", user_prompt))
        return next(self.drafts)


def _day_sixteen(provider, quality):
    state = PlayerState(
        player_name="林见微",
        age=28,
        week=3,
        current_round=0,
        timeline=build_daily_timeline(start_date="2026-01-05", day_index=15),
        timeline_version=2,
        character_settings={
            "era": {"year": 2026, "era_description": "2026年的上海"},
            "relationships": {
                "key_people": [{"name": "苏晚晴", "role": "摄影师", "relationship": "合作伙伴"}]
            },
        },
    )
    world = WorldModel.from_player_state(state)
    budget = resolve_narrative_budget("round", "generate", quality, "zh")
    tracker = GenerationCallTracker(budget)
    event = StoryGenerator(provider, quality_level=quality).generate_round_event(
        player_state=state.to_dict(),
        language="zh",
        round_number=0,
        round_context="",
        character_settings=state.character_settings,
        world_model=world,
        option_generator=OptionGenerator(provider),
        stream_callback=provider.streamed.append,
        generation_tracker=tracker,
        narrative_budget=budget,
        last_round_full_story=_OLD,
    )
    assert provider.streamed == [event.event_description]
    assert tracker.option_calls == 1
    return event, tracker


def test_fast_checks_ledger_before_delivery_without_judge_calls():
    provider = ScriptedProvider([_WRONG_ROLE, _RIGHT_ROLE])
    event, tracker = _day_sixteen(provider, "fast")

    assert event.event_description == _RIGHT_ROLE
    assert (tracker.prose_calls, tracker.validation_calls) == (2, 0)
    assert "权威事实账本冲突" in provider.calls[1][1]


def test_fast_cannot_fall_back_to_a_repeated_identity_conflict():
    provider = ScriptedProvider([_WRONG_ROLE, _WRONG_ROLE])
    with pytest.raises(StoryGenerationFailure):
        _day_sixteen(provider, "fast")
    assert [kind for kind, _ in provider.calls] == ["prose", "prose"]
    assert provider.streamed == []


@pytest.mark.parametrize(
    "bad_revision",
    [
        _FIRST.replace("林见微回到", "我回到"),
        _OLD,
        _FIRST + "\n\n苏晚晴点头。" * 6,
    ],
    ids=["first-person", "previous-day-copy", "fragmented-paragraphs"],
)
def test_revision_must_pass_local_checks_before_spending_last_judgment(bad_revision):
    provider = ScriptedProvider(
        [_FIRST, bad_revision, _FIXED],
        [_CONFLICT, '{"issues":[],"should_retry":false}'],
    )
    event, tracker = _day_sixteen(provider, "expert")

    assert event.event_description == _FIXED
    assert (tracker.prose_calls, tracker.validation_calls) == (3, 2)
    assert [kind for kind, _ in provider.calls] == [
        "prose",
        "validation",
        "prose",
        "prose",
        "validation",
        "option",
    ]
    assert _FIXED in provider.calls[4][1]


@pytest.mark.parametrize("local_rejection", [False, True])
def test_two_distinct_conflicts_do_not_start_an_unverifiable_draft(local_rejection):
    second_conflict = json.dumps(
        {
            "should_retry": True,
            "issues": [
                {
                    "dimension": "identity",
                    "severity": "CRITICAL",
                    "description": "人物身份冲突",
                    "fix_suggestion": "保留原身份",
                }
            ],
        }
    )
    drafts = [_FIRST, _FIXED, _FIRST]
    expected_calls = ["prose", "validation", "prose", "validation"]
    if local_rejection:
        drafts.insert(1, _OLD)
        expected_calls.insert(2, "prose")
    provider = ScriptedProvider(drafts, [_CONFLICT, second_conflict])

    with pytest.raises(StoryGenerationFailure) as failure:
        _day_sixteen(provider, "expert")
    assert [kind for kind, _ in provider.calls] == expected_calls
    assert failure.value.findings[0].message == "人物身份冲突"
    assert provider.streamed == []


@pytest.mark.parametrize("source", ["initial", "quick", "consistency", "repeated"])
def test_over_limit_revision_cannot_use_up_a_judgment_or_reach_options(monkeypatch, source):
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "false")
    oversized = _FIRST + _SCENE * 40
    first = {
        "initial": [],
        "quick": [_FIRST.replace("林见微回到", "我回到")],
        "consistency": [_FIRST],
        "repeated": [_OLD],
    }[source]
    verdicts = [_CONFLICT] if source == "consistency" else []
    provider = ScriptedProvider(
        [*first, oversized, _FIXED], [*verdicts, '{"issues":[],"should_retry":false}']
    )
    event, tracker = _day_sixteen(provider, "expert")
    assert event.event_description == _FIXED
    assert tracker.prose_calls == len(first) + 2
    assert tracker.validation_calls == len(verdicts) + 1
    assert all(oversized not in text for kind, text in provider.calls if kind != "prose")
    assert provider.calls[-2][0] == "validation" and _FIXED in provider.calls[-2][1]
    assert provider.calls[-1][0] == "option" and _FIXED in provider.calls[-1][1]
