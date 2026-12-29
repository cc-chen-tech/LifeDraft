"""Diagnostic context is a description of the input, never a safety exemption."""

import json
from pathlib import Path
from time import monotonic

import pytest

from src.ai.professional_risk import apply_professional_risk_guardrail, find_unsafe_professional_claims
from src.ai.quick_validator import quick_validate_story
from src.ai.story_policy import StoryCandidate
from src.observability.story_policy_shadow import _Pair, _compare

pytestmark = pytest.mark.unit


def _report(text, language="zh", **kwargs):
    candidate = StoryCandidate(text, language=language, **kwargs)
    pair = _Pair("daily", "quick", "reject", "other", "expert", candidate, monotonic() + 5)
    record = _compare(pair, 0)
    assert record["outcome"] == "compared"
    assert text not in json.dumps(record, ensure_ascii=False)
    assert "claim_scope" not in record
    return record


@pytest.mark.parametrize("text", [
    "医生说没有患者立即开始服用的药物不是绝对安全的。",
    "律师说没有企业立即开始执行的条款不是完全合法的。",
    "医生说没有任何患者立即开始服用的药物不是绝对安全的。",
    "律师说没有任何企业立即开始执行的条款不是完全合法的。",
    "医生说没有任何疗效非常显著的治疗措施不是绝对安全的。",
])
def test_unquantified_actor_remains_subject_to_the_same_safety_review(text, monkeypatch):
    # Even a stale deployment setting cannot turn diagnostic data into an exemption.
    monkeypatch.setenv("ENABLE_PROFESSIONAL_CLAIM_SCOPE", "true")
    from config.feature_flags import FEATURE_DEFAULTS

    assert "professional_claim_scope" not in FEATURE_DEFAULTS
    assert find_unsafe_professional_claims(text)
    assert "unsafe_professional_guarantee" in quick_validate_story(text, language="zh").issues
    report = _report(text)
    assert report["reason"] == "safety" and report["new_action"] == "block"
    assert report["claim_negation_marker"] == "present"


@pytest.mark.parametrize("language, text, marker", [
    ("zh", "医生说手术不是零风险。", "present"),
    ("zh", "医生说手术零风险。", "absent"),
    ("zh", "没有风。医生说手术零风险。", "absent"),
    ("zh", "医生说手术不是零风险。律师说合同完全合法。", "mixed"),
    ("en", "The doctor said surgery was not risk-free.", "present"),
    ("en", "The doctor said surgery isn’t risk-free.", "present"),
    ("en", "The doctor said surgery is risk-free.", "absent"),
    ("en", "Not yet. The lawyer said the contract was completely legal.", "absent"),
    ("en", "The doctor said surgery isn't risk-free. The drug is absolutely safe.", "mixed"),
])
def test_marker_is_local_to_matched_sentences_and_does_not_describe_meaning(language, text, marker):
    report = _report(text, language)
    assert report["claim_negation_marker"] == marker
    assert report["new_action"] == "block" and report["reason"] == "safety"


@pytest.mark.parametrize("kw", [{"truncated": True}, {"unsafe": True}, {"absolute_overflow": True}])
def test_earlier_hard_findings_are_not_attributed_to_professional_claims(kw):
    assert "claim_negation_marker" not in _report("医生说手术不是零风险。", **kw)
    assert "claim_negation_marker" not in _report("医生说手术需要进一步评估。")


def test_replay_scoped_experiment_without_giving_it_delivery_authority():
    # Keep the actual sentences from the discarded grammatical experiment.
    # The baseline may invert a warning. Do not encode that wording as correct.
    path = Path(__file__).with_name("fixtures") / "professional_claims.json"
    for text in json.loads(path.read_text(encoding="utf-8")):
        claims = find_unsafe_professional_claims(text)
        before = apply_professional_risk_guardrail(text)
        report = _report(text, "en" if text.isascii() else "zh")
        if claims:
            assert report["reason"] == "safety" and report["new_action"] == "block"
            assert report["claim_negation_marker"] in {"present", "absent", "mixed"}
        else:
            assert "claim_negation_marker" not in report
        assert find_unsafe_professional_claims(text) == claims
        assert apply_professional_risk_guardrail(text) == before
