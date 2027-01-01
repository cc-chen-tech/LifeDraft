"""The subscriber sees exactly one restart for each new round draft."""

import pytest

from src.ai.budgets import GenerationCallTracker, resolve_narrative_budget
from src.ai.story_exceptions import StoryGenerationFailure
from src.api.services.event_generation_operation import (
    EventGenerationKey,
    EventGenerationOperation,
)
from src.game.world_model import WorldModel
from tests.story_round_transport import round_settings, round_transport
from tests.test_generation_prompt_http_contracts import _PROSE, _event, _provider, _state


def _subscription():
    operation = EventGenerationOperation(EventGenerationKey(1, 52, 0))
    phases = []

    def publish(value):
        operation.publish_phase(value)
        phases.append(value.get("phase") if isinstance(value, dict) else value)

    return operation, phases, publish


@pytest.mark.parametrize(
    ("language", "reason"),
    [("zh", "consistency")]
    + [(lang, issue) for lang in ("zh", "en") for issue in ("overlength", "person", "repeat")],
)
def test_each_repaired_round_restarts_subscribers_once(language, reason):
    state = _state(language)
    valid = _PROSE[language]
    first = {
        "consistency": "林岚今年三十五岁。" + valid,
        "overlength": ("雾" * 1500 + "。") if language == "zh" else ("Mist. " * 960).strip(),
        "person": ("我打开了书店。" if language == "zh" else "I opened the shop. ") + valid,
        "repeat": ("大雨过后，巷口的石板路露出一排脚印。" * 10 if language == "zh"
                   else "Footprints crossed the wet stones after the rain. " * 12).strip(),
    }[reason]
    op, phases, publish = _subscription()
    with round_settings(), _provider("fast", first, valid, _event(language)) as (gen, calls):
        result = gen.generate_round_event(
            state.to_dict(), language, 0, "", state.character_settings,
            world_model=WorldModel.from_player_state(state),
            last_round_full_story=first if reason == "repeat" else "",
            stream_callback=op.publish_story, status_callback=publish,
        )
    snapshot = op.snapshot_after(-1)
    assert len(calls) == 3
    assert result.event_description == valid
    assert [text for _, text in snapshot.chunks] == [valid]
    assert phases.count("retry") == snapshot.retry_version == 1
    assert snapshot.retry_payload["attempt"] == 2
    assert snapshot.retry_payload["max_attempts"] == 2


@pytest.mark.parametrize("bound", ["weekly", "physical"])
def test_no_restart_after_last_permitted_request(bound):
    state = _state("zh")
    tracker = GenerationCallTracker(resolve_narrative_budget("round", "generate", "fast", "zh"))
    if bound == "weekly":
        state.timeline = state.timeline_version = None
    else:
        tracker.consume("prose", dispatched=True)
    op, phases, publish = _subscription()
    with round_settings(), _provider("fast", "林岚今年35岁。" + _PROSE["zh"]) as (gen, calls):
        with pytest.raises(StoryGenerationFailure) as failure:
            gen.generate_round_event(
                state.to_dict(), "zh", 0, "", state.character_settings,
                generation_tracker=tracker, world_model=WorldModel.from_player_state(state),
                stream_callback=op.publish_story, status_callback=publish,
            )
    assert len(calls) == 1
    assert failure.value.attempts_used == tracker.prose_calls == (1 if bound == "weekly" else 2)
    snapshot = op.snapshot_after(-1)
    assert not snapshot.chunks
    assert "retrying" not in phases and "retry" not in phases
    assert snapshot.retry_version == 0 and not snapshot.retry_payload


@pytest.mark.parametrize("language", ["zh", "en"])
def test_an_accepted_round_never_resets_subscribers(language):
    state = _state(language)
    op, phases, publish = _subscription()
    with round_settings(), _provider("fast", _PROSE[language], _event(language)) as (gen, calls):
        result = gen.generate_round_event(
            state.to_dict(), language, 0, "", state.character_settings,
            world_model=WorldModel.from_player_state(state),
            stream_callback=op.publish_story, status_callback=publish,
        )
    snapshot = op.snapshot_after(-1)
    assert len(calls) == 2 and result.event_description == _PROSE[language]
    assert [text for _, text in snapshot.chunks] == [_PROSE[language]]
    assert phases.count("generating_story") == 1
    assert "retry" not in phases and snapshot.retry_version == 0


@pytest.mark.parametrize("language", ["zh", "en"])
def test_continuation_can_use_the_last_prose_call_without_starting_a_repair(language):
    first = "我把纸条" if language == "zh" else "I folded the"
    rest = "放在柜台上。" if language == "zh" else " note on the counter."
    op, phases, publish = _subscription()
    with round_settings(), round_transport(
        (first, "length"), rest, quality="fast", language=language
    ) as (generate, args, tracker, calls, chunks):
        with pytest.raises(StoryGenerationFailure) as error:
            generate(**args, status_callback=publish)
    assert len(calls) == tracker.prose_calls == error.value.attempts_used == 2
    assert not chunks
    assert "retry" not in phases
    assert op.snapshot_after(-1).retry_version == 0
