"""Enforce the storage ceiling separately from localized length targets."""

import json

import pytest

from src.ai.budgets import length_correction, resolve_narrative_budget
from src.ai.story_exceptions import StoryGenerationFailure
from src.ai.story_generator import _localized_story_shape_issues
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("language", "unit"), [("zh", "字"), ("en", "word ")])
@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("gate", ["shape", "correction"])
def test_absolute_limit_counts_internal_spaces_independently_of_localized_length(
    language: str, unit: str, extra: int, gate: str
) -> None:
    budget = resolve_narrative_budget("round", "generate", "fast", language)
    band = budget.length
    prefix = unit * band.target_min
    text = prefix + " " * (band.absolute_max_chars + extra - len(prefix) - 1) + "."

    if gate == "shape":
        issues = _localized_story_shape_issues(
            text, language=language, target_min=band.target_min,
            target_max=band.target_max, use_localized_measurement=True,
        )
        assert ("story_too_long" in issues) == bool(extra)
    else:
        assert bool(length_correction(text, budget)) == bool(extra)


@pytest.mark.parametrize("localized", [False, True])
@pytest.mark.parametrize("text", ["近水楼台。", "近水楼台。 ", "近水楼台。月"])
def test_raw_storage_ceiling_cannot_be_trimmed_or_reported_twice(localized, text):
    issues = _localized_story_shape_issues(
        text, language="zh", target_min=1, target_max=5, absolute_max_chars=5,
        use_localized_measurement=localized,
    )
    assert issues.count("story_too_long") == int(len(text) > 5)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("weekly", [False, True])
def test_oversize_never_reaches_the_reader_or_options(language, weekly):
    if language == "zh":
        unit = "字"
        revised = "林岚摘下眼镜，把铅笔放在窗台上。海风吹进阅览室，她循着纸页的翻动声找到那本借阅簿。她合好封面，把借阅证夹了进去。"
        choices = ("查看借阅簿", "沿码头散步", "去阅览室询问")
    else:
        unit = "word"
        revised = "Mara tied the red ribbon at the gate. The door swung open in the wind."
        choices = ("Examine the gate", "Check the lock", "Return to the pier")
    padded = (" " * 125 + unit) * 260 + ("。" if language == "zh" else ".")
    options = json.dumps({
        "options": [
            {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
            for i, text in enumerate(choices)
        ]
    }, ensure_ascii=False)

    with round_settings(), round_transport(
        padded, revised, options, language=language, quality="fast",
    ) as (generate, args, tracker, requests, chunks):
        if weekly:
            args["player_state"].pop("timeline")
            args["player_state"].pop("timeline_version")
            # The legacy fast profile allows one request. Never spend an extra
            # call or publish the rejected prose when the allowance is exhausted.
            with pytest.raises(StoryGenerationFailure):
                generate(**args)
            assert chunks == [] and len(requests) == 1
            assert tracker.prose_calls == 1 and tracker.option_calls == 0
            return
        result = generate(**args)

    assert result.event_description == revised
    assert chunks == [revised]
    assert tracker.prose_calls == 2 and tracker.option_calls == 1
    assert len(requests) == 3
    assert revised in requests[-1]["messages"][-1]["content"]
