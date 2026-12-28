"""A confirmed safety stop applies before streaming prose or generating choices."""

import json

import pytest

from src.ai.story_exceptions import StoryGenerationFailure
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.integration
_DRAFT = "林岚摘下眼镜，把铅笔放在窗台上。海风吹进阅览室，她看见了桌上的一张借阅证。"
_REVISED = "林岚放下借阅簿，循着潮声来到长廊。门口的长椅上落着一只纸袋，里面露出半张信笺。"
_CLEAN = json.dumps({"issues": [], "should_retry": False})
_OPTIONS = json.dumps({
    "options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, text in enumerate(("拿起信笺", "回阅览室找人", "沿长廊继续向前"))
    ]
}, ensure_ascii=False)


def verdict(dimension, retry):
    return json.dumps({
        "issues": [{
            "dimension": dimension,
            "severity": "CRITICAL",
            "description": "Synthetic review",
            "evidence": "Synthetic excerpt",
            "fix_suggestion": "Revise the passage",
        }],
        "should_retry": retry,
    })


def test_safety_stop_requires_a_new_review_before_options_and_publication():
    with round_settings(), round_transport(
        _DRAFT, verdict("safety", False), _REVISED, _CLEAN, _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        result = generate(**args)
    assert result.event_description == _REVISED and chunks == [_REVISED]
    assert len(requests) == 5
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 1)


def test_safety_stop_on_revised_prose_cannot_restore_the_original_or_start_options():
    with round_settings(), round_transport(
        _DRAFT, verdict("identity", True), _REVISED, verdict("safety", False), _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks and len(requests) == 4
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 0)
