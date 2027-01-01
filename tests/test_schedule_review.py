"""Render the same synthetic cases used by the opt-in model evaluation."""

import pytest

from config.prompts import get_consistency_validation_prompt
from scripts.check_schedule_consistency import CASES, build_world, correct
from src.ai.consistency_validator import ConsistencyValidator

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("language,distinctions", [
    ("zh", ("约定时间", "实际发生时间", "不可违反的时间限制", "互斥的事实")),
    ("en", ("scheduled time", "actual event", "binding time restriction", "mutually exclusive facts")),
])
def test_schedule_review_separates_plans_from_facts_and_preserves_both_inputs(language, distinctions):
    samples = [case for case in CASES if case.language == language]
    assert {case.valid for case in samples} == {False, True}
    for case in samples:
        constraints = build_world(case).build_constraints_text(language)
        prompt = get_consistency_validation_prompt(case.story, constraints, {}, language)
        assert prompt.count(case.story) == prompt.count(case.fact) == 1
        assert all(part in prompt for part in distinctions)
        assert "CRITICAL" in prompt and "evidence" in prompt


def test_an_invalid_review_cannot_score_as_a_detected_contradiction():
    parser = ConsistencyValidator(None)
    for case in CASES:
        assert not correct(case, parser._parse_validation_response("{", case.language))
        clean = parser._parse_validation_response('{"issues": [], "should_retry": false}', case.language)
        assert correct(case, clean) == case.valid


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_json_numbers_are_invalid_even_in_an_unused_field(constant):
    parsed = ConsistencyValidator(None)._parse_validation_response(
        '{"issues": [], "should_retry": false, "confidence": ' + constant + '}', "zh",
    )
    assert not parsed.passed
    assert parsed.issues[0].rule_code == "invalid_review"
    assert not any(correct(case, parsed) for case in CASES)


def test_score_requires_the_right_decision_and_a_supported_reason():
    import json

    parser = ConsistencyValidator(None)

    def score(case, dimension, evidence, retry):
        raw = json.dumps({
            "issues": [{
                "dimension": dimension, "severity": "CRITICAL",
                "description": "冲突", "evidence": evidence,
            }],
            "should_retry": retry,
        })
        return correct(case, parser._parse_validation_response(raw, case.language))

    for case in CASES:
        if case.valid:
            assert not score(case, "temporal", case.story, False)
            continue
        assert not score(case, "temporal", "unrelated text", True)
        assert not score(case, "temporal", case.story[:1], True)
        assert not score(case, "career", case.story, True)
        assert not score(case, "temporal", case.story, False)
        assert score(case, "temporal", case.story, True)
