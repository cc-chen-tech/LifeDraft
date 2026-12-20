"""Provider-facing contracts for shared narrative call accounting."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from src.ai.quick_validator import QuickValidationResult

from config.feature_flags import reset_features, set_feature
from src.game.daily_timeline import build_daily_timeline
from src.ai.budgets import (
    GenerationBudgetExceeded,
    GenerationCallTracker,
    GenerationDeadlineExceeded,
    GenerationOperation,
    NarrativeKind,
    resolve_narrative_budget,
)
from src.ai.client import AIClient
from src.ai.consistency_validator import (
    ConsistencyIssue,
    ConsistencyValidator,
    ValidationResult,
)
from src.ai.generator import EventGenerator
from src.ai.option_generator import OptionGenerator
from src.ai.story_generator import StoryGenerator, _localized_story_shape_issues
from src.ai.story_rewriter import StoryRewriter
from src.ai.truncation_recovery import AIResponseTruncatedError, CompletionPart, TruncationRecovery
from src.game.character_creation import CharacterCreator
from src.game.story_service import StoryService

pytestmark = [pytest.mark.unit]


def test_daily_dict_world_model_downgrades_stale_projection_and_exposes_tail() -> None:
    set_feature("daily_world_projection_v1", True)
    try:
        model = StoryGenerator._build_world_model_from_state_dict(
            {
                "week": 1,
                "player_name": "孙悟空",
                "timeline": build_daily_timeline(start_date="2026-08-01", day_index=2),
                "timeline_version": 2,
                "day_history": [
                    {
                        "day_index": 1,
                        "event_id": "event-1",
                        "revision": 1,
                        "story_date": "2026-08-02",
                        "event_description": "孙悟空已经回到花果山。",
                        "choice": "进入水帘洞",
                    }
                ],
                "world_model_data": {
                    "character_locations": {
                        "孙悟空": {"location": "旧东海", "region": "东海"}
                    }
                },
                "world_projection_state": {
                    "version": 1,
                    "applied_through_day_index": 0,
                    "projected_through_day_index": 0,
                    "pending_from_day_index": 1,
                    "world": {
                        "location_updates": [
                            {
                                "character": "孙悟空",
                                "location": "花果山",
                                "region": "傲来国",
                                "source": {
                                    "event_id": "event-0",
                                    "revision": 1,
                                    "day_index": 0,
                                },
                            }
                        ]
                    },
                },
            }
        )

        assert model.character_locations == {}
        assert "花果山" in model.soft_context
        assert "旧东海" in model.soft_context
        assert "孙悟空已经回到花果山。" in model.canonical_tail
        assert "进入水帘洞" in model.canonical_tail
    finally:
        reset_features()


@pytest.mark.parametrize(
    ("quality", "language", "text"),
    [
        ("fast", "zh", "他" * 500),
        ("expert", "zh", "他" * 1000),
        ("master", "zh", "他" * 1600),
        ("fast", "en", "word " * 300),
        ("expert", "en", "word " * 600),
        ("master", "en", "word " * 1000),
    ],
)
def test_round_runtime_shape_uses_each_localized_quality_band(
    quality: str, language: str, text: str
) -> None:
    budget = resolve_narrative_budget("round", "generate", quality, language)

    issues = _localized_story_shape_issues(
        text,
        language=language,
        target_min=budget.length.target_min,
        target_max=budget.length.target_max,
        use_localized_measurement=True,
    )

    assert "story_too_short" not in issues
    assert "story_too_long" not in issues


class RecordingClient:
    def __init__(self, response: str = "完整故事。") -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []
        self.model = "test-model"

    def call(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.response


def _tracker(*, quality: str = "expert") -> GenerationCallTracker:
    return GenerationCallTracker(
        resolve_narrative_budget(
            NarrativeKind.ROUND,
            GenerationOperation.GENERATE,
            quality,
            "zh",
        )
    )


def test_story_provider_call_consumes_prose_before_invocation() -> None:
    client = RecordingClient()
    generator = StoryGenerator(client, quality_level="expert")
    tracker = _tracker()

    for _ in range(5):
        generator._call_required_round_story(
            language="zh",
            generation_tracker=tracker,
            system_prompt="system",
            user_prompt="story",
            max_tokens=4096,
        )

    with pytest.raises(GenerationBudgetExceeded, match="prose"):
        generator._call_required_round_story(
            language="zh",
            generation_tracker=tracker,
            system_prompt="system",
            user_prompt="story",
            max_tokens=4096,
        )

    assert len(client.calls) == 5
    assert tracker.prose_calls == 5


def test_retry_wrapper_propagates_budget_exhaustion_without_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AIClient(api_key="test-key", model="test-model")
    # fast 档 prose_call_limit=2；先用完 1 次预算（模拟已经做过一次成功生成），
    # 让 call_with_retry 的首次 attempt 仍能 consume（2 == 2 通过），但进入
    # retry 后第 2 次 consume（2+1=3）必须 raise GenerationBudgetExceeded。
    tracker = _tracker(quality="fast")
    tracker.consume("prose")
    tracker.consume("prose")
    provider_call_count = 0

    def unexpected_call(**_kwargs: Any) -> str:
        nonlocal provider_call_count
        provider_call_count += 1
        return "unexpected"

    monkeypatch.setattr(client, "call", unexpected_call)

    with pytest.raises(GenerationBudgetExceeded):
        client.call_with_retry(
            system_prompt="system",
            user_prompt="story",
            retry_count=3,
            generation_tracker=tracker,
        )

    assert provider_call_count == 0


@pytest.mark.parametrize(
    ("quality", "expected_tokens"), [("fast", 4096), ("expert", 4096), ("master", 4096)]
)
def test_legacy_event_entry_passes_active_quality_to_prompt_and_budget(
    monkeypatch: pytest.MonkeyPatch, quality: str, expected_tokens: int
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    captured_quality: list[str] = []

    def prompt_builder(*_args: Any, **kwargs: Any) -> str:
        captured_quality.append(kwargs["quality_level"])
        return "story prompt"

    monkeypatch.setattr("src.ai.story_generator.get_story_only_prompt", prompt_builder)
    monkeypatch.setattr(
        "src.ai.quick_validator.quick_validate_story",
        lambda **_kwargs: QuickValidationResult(passed=True),
    )
    client = RecordingClient("林岚按约定抵达车站，与伙伴确认下一步安排。")
    generator = StoryGenerator(client, quality_level=quality)

    class Options:
        def generate_options_only(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                event_description=kwargs["story_description"],
                options=[SimpleNamespace(text="继续", effects={})] * 3,
            )

        def validate_and_fix_relationships(self, *_args: Any) -> None:
            return None

        def validate_event_quality(self, *_args: Any) -> None:
            return None

        def ensure_options_consistency(self, **_kwargs: Any) -> None:
            return None

    event = generator.generate_event(
        player_state={"week": 1, "relationships": {}},
        language="zh",
        retry_count=1,
        character_settings={},
        option_generator=Options(),
    )

    assert len(event.options) == 3
    assert captured_quality == [quality]
    assert client.calls[0]["max_tokens"] == expected_tokens


def test_daily_legacy_story_entry_injects_resolved_tail_and_only_projection_habits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_feature("daily_world_projection_v1", True)
    captured: dict[str, Any] = {}

    def prompt_builder(*args: Any, **_kwargs: Any) -> str:
        captured["last_event_description"] = args[5]
        captured["character_habits"] = args[14]
        return "story prompt"

    monkeypatch.setattr("src.ai.story_generator.get_story_only_prompt", prompt_builder)
    monkeypatch.setattr(
        "src.ai.quick_validator.quick_validate_story",
        lambda **_kwargs: QuickValidationResult(passed=True),
    )
    client = RecordingClient(
        "孙悟空回到花果山，沿着石阶走进水帘洞，与群猴确认山中近况。"
    )
    generator = StoryGenerator(client, quality_level="expert")

    class Options:
        def generate_options_only(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                event_description=kwargs["story_description"],
                options=[SimpleNamespace(text="继续", effects={})] * 3,
            )

        def validate_and_fix_relationships(self, *_args: Any) -> None:
            return None

        def validate_event_quality(self, *_args: Any) -> None:
            return None

        def ensure_options_consistency(self, **_kwargs: Any) -> None:
            return None

    state = {
        "week": 1,
        "timeline": build_daily_timeline(start_date="2026-08-01", day_index=2),
        "timeline_version": 2,
        "day_history": [
            {
                "day_index": 1,
                "event_id": "event-1",
                "revision": 1,
                "story_date": "2026-08-02",
                "event_description": "孙悟空已经回到花果山。",
                "choice": "进入水帘洞",
            }
        ],
        "world_model_data": {},
        "character_habits": [{"character": "孙悟空", "habit": "旧日巡海"}],
        "world_projection_state": {
            "version": 1,
            "applied_through_day_index": 0,
            "pending_from_day_index": 1,
            "world": {
                "habit_updates": [
                    {
                        "character": "孙悟空",
                        "habit": "清晨巡视花果山",
                        "source": {
                            "event_id": "event-0",
                            "revision": 1,
                            "day_index": 0,
                        },
                    }
                ]
            },
        },
    }
    try:
        generator.generate_event(
            player_state=state,
            language="zh",
            retry_count=1,
            character_settings={},
            character_habits=state["character_habits"],
            option_generator=Options(),
        )
    finally:
        reset_features()

    assert "孙悟空已经回到花果山。" in captured["last_event_description"]
    assert "进入水帘洞" in captured["last_event_description"]
    assert "旧日巡海" in captured["last_event_description"]
    assert captured["character_habits"] == []
    assert "清晨巡视花果山" in captured["last_event_description"]


def test_direct_daily_round_entry_builds_projection_world_when_model_not_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_feature("daily_world_projection_v1", True)
    captured: dict[str, Any] = {}

    def prompt_builder(*args: Any, **kwargs: Any) -> str:
        captured["round_context"] = args[3]
        captured["established_facts"] = kwargs["established_facts"]
        captured["character_habits"] = kwargs["character_habits"]
        captured["world_model"] = kwargs["world_model"]
        return "round prompt"

    monkeypatch.setattr("src.ai.story_generator.get_round_event_prompt", prompt_builder)
    monkeypatch.setattr(
        "src.ai.quick_validator.quick_validate_story",
        lambda **_kwargs: SimpleNamespace(
            passed=True,
            issues=[],
            warnings=[],
            findings=[],
        ),
    )
    monkeypatch.setattr(
        "src.ai.consistency_validator.ConsistencyValidator.validate_story",
        lambda *_args, **_kwargs: ValidationResult(passed=True, issues=[]),
    )
    story = "孙悟空在花果山巡视群猴并核对山中近况。" * 60
    generator = StoryGenerator(RecordingClient(story), quality_level="expert")

    class Options:
        def generate_options_only(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                event_description=kwargs["story_description"],
                options=[SimpleNamespace(text="继续", effects={})] * 3,
            )

        def validate_and_fix_relationships(self, *_args: Any) -> None:
            return None

        def validate_options_consistency(self, **_kwargs: Any) -> list:
            return []

        def ensure_options_consistency(self, **_kwargs: Any) -> None:
            return None

    source = {"event_id": "event-0", "revision": 1, "day_index": 0}
    state = {
        "week": 1,
        "timeline": build_daily_timeline(start_date="2026-08-01", day_index=1),
        "timeline_version": 2,
        "day_history": [],
        "world_model_data": {
            "character_locations": {"孙悟空": {"location": "旧东海", "region": "东海"}}
        },
        "established_facts": [
            {
                "subject": "孙悟空",
                "category": "situation",
                "fact": "legacy-situation",
            }
        ],
        "character_habits": [{"character": "孙悟空", "habit": "legacy-habit"}],
        "world_projection_state": {
            "version": 1,
            "applied_through_day_index": 0,
            "pending_from_day_index": None,
            "world": {
                "fact_updates": [
                    {
                        "subject": "孙悟空",
                        "category": "situation",
                        "fact": "projection-situation",
                        "source": source,
                    }
                ],
                "habit_updates": [
                    {
                        "character": "孙悟空",
                        "habit": "projection-habit",
                        "source": source,
                    }
                ],
                "location_updates": [
                    {
                        "character": "孙悟空",
                        "location": "花果山",
                        "region": "傲来国",
                        "source": source,
                    }
                ],
            },
        },
    }
    try:
        generator.generate_round_event(
            player_state=state,
            language="zh",
            round_number=0,
            round_context="原始上下文",
            character_settings={},
            established_facts=state["established_facts"],
            character_habits=state["character_habits"],
            world_model=None,
            option_generator=Options(),
        )
    finally:
        reset_features()

    assert captured["world_model"].character_locations["孙悟空"].location == "花果山"
    assert [fact["fact"] for fact in captured["established_facts"]] == [
        "projection-situation"
    ]
    assert [habit["habit"] for habit in captured["character_habits"]] == [
        "projection-habit"
    ]
    assert "legacy-situation" in captured["round_context"]
    assert "legacy-habit" in captured["round_context"]


def test_option_provider_call_consumes_option_allowance_before_invocation() -> None:
    content = json.dumps(
        {
            "options": [
                {"text": "接受邀请", "effects": {"mood": 1}},
                {"text": "谨慎询问", "effects": {"knowledge": 1}},
                {"text": "暂时拒绝", "effects": {"energy": 1}},
            ]
        },
        ensure_ascii=False,
    )
    client = RecordingClient(content)
    generator = OptionGenerator(client)
    tracker = _tracker()

    for _ in range(2):
        generator.generate_options_only(
            story_description="他收到了一封邀请函。",
            player_state={},
            language="zh",
            generation_tracker=tracker,
        )

    fallback = generator.generate_options_only(
        story_description="他收到了一封邀请函。",
        player_state={},
        language="zh",
        generation_tracker=tracker,
    )

    assert len(client.calls) == 2
    assert tracker.option_calls == 2
    assert len(fallback.options) == 3


def test_option_and_consistency_calls_forward_tracker_and_remaining_deadline() -> None:
    option_content = json.dumps(
        {
            "options": [
                {"text": "接受邀请", "effects": {}},
                {"text": "谨慎询问", "effects": {}},
                {"text": "暂时拒绝", "effects": {}},
            ]
        },
        ensure_ascii=False,
    )
    option_client = RecordingClient(option_content)
    option_tracker = _tracker()
    OptionGenerator(option_client).generate_options_only(
        story_description="他收到了一封邀请函。",
        player_state={},
        language="zh",
        generation_tracker=option_tracker,
    )

    validation_client = RecordingClient('{"issues": []}')
    validation_tracker = _tracker()
    ConsistencyValidator(validation_client).validate_story(
        story_text="他按约定抵达车站。",
        world_model=SimpleNamespace(build_constraints_text=lambda _language: "facts"),
        player_state_dict={},
        character_settings={},
        language="zh",
        generation_tracker=validation_tracker,
        max_output_tokens=2048,
    )

    for call, tracker in (
        (option_client.calls[0], option_tracker),
        (validation_client.calls[0], validation_tracker),
    ):
        assert call["generation_tracker"] is tracker
        assert 0 < call["request_timeout"] <= tracker.budget.total_deadline_seconds


class RecordingOptionService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def generate_options_only(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "options"


def test_options_only_facade_creates_active_quality_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    facade = EventGenerator.__new__(EventGenerator)
    facade.quality_level = "master"
    facade.option_gen = RecordingOptionService()

    result = facade.generate_options_only("story", {}, language="en", retry_count=9)

    assert result == "options"
    call = facade.option_gen.calls[0]
    tracker = call["generation_tracker"]
    assert tracker.budget.quality_level == "master"
    assert tracker.budget.language == "en"
    assert call["retry_count"] == tracker.budget.option_call_limit == 2


def test_ai_client_rechecks_deadline_after_waiting_for_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    tracker = GenerationCallTracker(
        resolve_narrative_budget("round", "generate", "fast", "zh"),
        clock=lambda: now[0],
    )
    tracker.consume("prose")
    provider_calls = 0

    class AdvancingSemaphore:
        def __enter__(self) -> None:
            now[0] = 61.0

        def __exit__(self, *_args: Any) -> None:
            return None

    class Completions:
        def create(self, **_kwargs: Any) -> None:
            nonlocal provider_calls
            provider_calls += 1

    client = AIClient(api_key="test-key", model="test-model")
    client._semaphore = AdvancingSemaphore()  # type: ignore[assignment]
    monkeypatch.setattr(
        client,
        "require_openai_client",
        lambda: SimpleNamespace(chat=SimpleNamespace(completions=Completions())),
    )

    with pytest.raises(GenerationDeadlineExceeded):
        client.call(
            system_prompt="system",
            user_prompt="story",
            generation_tracker=tracker,
        )

    assert provider_calls == 0


def test_consistency_provider_call_consumes_validation_and_uses_request_tokens() -> (
    None
):
    client = RecordingClient('{"issues": []}')
    validator = ConsistencyValidator(client)
    tracker = _tracker()
    world_model = SimpleNamespace(build_constraints_text=lambda _language: "facts")

    result = validator.validate_story(
        story_text="他按约定抵达车站。",
        world_model=world_model,
        player_state_dict={},
        character_settings={},
        language="zh",
        generation_tracker=tracker,
        max_output_tokens=tracker.budget.max_output_tokens,
    )
    second = validator.validate_story(
        story_text="他按约定抵达车站。",
        world_model=world_model,
        player_state_dict={},
        character_settings={},
        language="zh",
        generation_tracker=tracker,
        max_output_tokens=tracker.budget.max_output_tokens,
    )

    assert result.passed
    assert second.passed
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == 4096
    assert tracker.validation_calls == 2


def test_soft_consistency_finding_does_not_consume_a_story_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = _tracker()
    replacement_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ConsistencyValidator,
        "validate_story",
        lambda *_args, **_kwargs: ValidationResult(
            passed=False,
            issues=[
                ConsistencyIssue(
                    dimension="location",
                    severity="WARNING",
                    description="旧地点仅供提示",
                    fix_suggestion="无需重写",
                )
            ],
        ),
    )
    generator = StoryGenerator(RecordingClient(), quality_level="expert")

    result = generator._validate_and_retry_story(
        story_text="孙悟空回到花果山。",
        world_model=SimpleNamespace(),
        player_state={},
        character_settings={},
        language="zh",
        original_prompt="prompt",
        sys_prompt="system",
        narrative_budget=tracker.budget,
        generation_tracker=tracker,
        story_call=lambda **kwargs: replacement_calls.append(kwargs) or "replacement",
    )

    assert result == "孙悟空回到花果山。"
    assert replacement_calls == []
    assert tracker.prose_calls == 0


class RecordingStreamGenerator:
    def __init__(self, quality_level: str = "expert") -> None:
        self.calls: list[dict[str, Any]] = []
        self.quality_level = quality_level

    def generate_stream(self, **kwargs: Any):
        self.calls.append(kwargs)
        tracker = kwargs["generation_tracker"]
        tracker.consume("prose")
        return iter(["开场故事。"])


def test_opening_stream_uses_opening_budget_and_shared_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    ai_generator = RecordingStreamGenerator()
    creator = CharacterCreator(ai_generator=ai_generator, language="zh")

    stream = creator.generate_opening_story(
        character_settings={"era": {"year": 2026}},
        player_name="林岚",
        life_vision="建立社区图书馆",
    )

    assert list(stream) == ["开场故事。"]
    assert len(ai_generator.calls) == 1
    call = ai_generator.calls[0]
    assert call["max_tokens"] == 1024
    assert "300-500字" in call["prompt"]
    assert "300-400字" not in call["prompt"]
    assert call["generation_tracker"].prose_calls == 1


@pytest.mark.parametrize(
    ("quality", "deadline"), [("fast", 60), ("expert", 120), ("master", None)]
)
def test_opening_inherits_active_quality_deadline(
    monkeypatch: pytest.MonkeyPatch, quality: str, deadline: int | None
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    generator = RecordingStreamGenerator(quality)
    creator = CharacterCreator(ai_generator=generator, language="en")

    list(
        creator.generate_opening_story(
            character_settings={"era": {"year": 2026}},
            player_name="Lin",
            life_vision="Build a library",
        )
    )

    tracker = generator.calls[0]["generation_tracker"]
    assert tracker.budget.quality_level == quality
    assert tracker.budget.total_deadline_seconds == deadline


class RecordingCompletionGenerator:
    quality_level = "expert"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def generate_completion(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        kwargs["generation_tracker"].consume("prose")
        return "林岚接受邀请后，与伙伴逐项核对合作条款，并约定明早继续讨论。"


def test_choice_continuation_uses_continuation_budget_and_shared_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    ai_generator = RecordingCompletionGenerator()
    service = StoryService(ai_generator, language="zh")

    result = service.generate_story_continuation(
        event_description="伙伴递来一份合作协议。",
        chosen_option="先核对条款",
        effects={},
    )

    assert result.endswith("。")
    assert len(ai_generator.calls) == 1
    call = ai_generator.calls[0]
    assert call["max_tokens"] == 1536
    assert "400-700字" in call["prompt"]
    assert "500-800字" not in call["prompt"]
    assert call["generation_tracker"].prose_calls == 1


def test_full_output_rewrite_uses_original_length_band_and_request_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    original = "甲" * 99 + "。"
    rewritten = "乙" * 99 + "。"
    client = RecordingClient(rewritten)
    rewriter = StoryRewriter(client, quality_level="expert")
    monkeypatch.setattr(
        rewriter,
        "_quick_validate_and_retry_rewrite",
        lambda **kwargs: kwargs["rewritten_story"],
    )

    result = rewriter.rewrite_story_segment(
        full_story=original,
        segment_to_replace=original[10:20],
        user_instruction="改写语气",
        character_settings={},
        story_context="",
        language="zh",
    )

    assert result == rewritten
    assert len(client.calls) == 1
    assert client.calls[0]["max_tokens"] == 4096
    assert "故事应该80-120字" in client.calls[0]["user_prompt"]


def test_regeneration_uses_active_master_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    client = RecordingClient("林岚在会议室重新审视方案，并决定先核对风险。")
    rewriter = StoryRewriter(client, quality_level="master")
    monkeypatch.setattr(
        "src.ai.quick_validator.quick_validate_story",
        lambda **_kwargs: QuickValidationResult(passed=True),
    )

    result = rewriter.regenerate_story(
        player_state={"week": 1, "relationships": {}},
        character_settings={},
        story_context="",
        language="zh",
    )

    assert result.endswith("。")
    assert len(client.calls) == 1
    assert client.calls[0]["max_tokens"] == 4096
    assert "1200-2200字" in client.calls[0]["user_prompt"]


def test_truncation_recovery_consumes_same_prose_allowance_and_stops_on_exhaustion() -> (
    None
):
    tracker = _tracker()
    tracker.consume("prose")  # originating generation call
    continuation_calls: list[dict[str, Any]] = []

    def continue_call(**kwargs: Any) -> CompletionPart:
        continuation_calls.append(kwargs)
        return CompletionPart("继续写出尚未完成的部分", "length", kwargs["max_tokens"])

    with pytest.raises(AIResponseTruncatedError):
        TruncationRecovery().recover(
            client_call=continue_call,
            system_prompt="system",
            original_prompt="story",
            partial_response="开头被截断",
            language="zh",
            generation_tracker=tracker,
        )

    assert [call["continuation_index"] for call in continuation_calls] == [1, 2, 3]
    assert tracker.prose_calls == 4
