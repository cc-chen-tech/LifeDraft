"""The shared prose guard must preserve an explicit warning and qualify real guarantees."""

import pytest

from src.ai.professional_risk import (
    apply_professional_risk_guardrail,
    find_unsafe_professional_claims,
)
from src.ai.quick_validator import quick_validate_story
from src.ai.text_quality import normalize_generated_story

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    "language, warning",
    [
        ("zh", "医生提醒她，手术并非零风险。"),
        ("zh", "医生说：“手术不是绝对安全的。”"),
        ("zh", "律师说，安排亲属代持并不保证合法。"),
        ("en", "The doctor stressed that surgery was not risk-free."),
        ("en", "The lawyer explained that the plan isn't completely legal."),
        ("en", "The doctor said surgery is not guaranteed safe."),
    ],
)
def test_direct_professional_warning_survives_both_gates(language, warning):
    assert not find_unsafe_professional_claims(warning)
    assert apply_professional_risk_guardrail(warning, language) == warning
    assert normalize_generated_story(warning, language=language) == warning
    assert (
        "unsafe_professional_guarantee"
        not in quick_validate_story(warning, language=language).issues
    )


@pytest.mark.parametrize(
    "language, warning, assertion",
    [
        ("zh", "医生说手术并非零风险，", "但药物绝对安全。"),
        ("zh", "律师说代持不是完全合法，", "另一种安排保证合法。"),
        (
            "en",
            "The doctor said surgery was not risk-free, ",
            "but this drug is absolutely safe.",
        ),
        (
            "en",
            "The lawyer said the route was not completely legal, ",
            "but this was a compliant path.",
        ),
    ],
)
def test_denial_scope_cannot_hide_a_second_claim(language, warning, assertion):
    original = warning + assertion
    assert find_unsafe_professional_claims(original)
    assert (
        "unsafe_professional_guarantee"
        in quick_validate_story(original, language=language).issues
    )
    result = apply_professional_risk_guardrail(original, language)
    assert result.startswith(warning)
    assert assertion not in result
    assert ("有资质的" if language == "zh" else "qualified") in result
    assert not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result, language) == result


@pytest.mark.parametrize(
    "language, text, claim",
    [
        ("zh", "医生宣布手术零风险。", "零风险"),
        ("en", "The doctor guaranteed safe surgery.", "guaranteed safe"),
        ("zh", "医生说这次治疗 risk-free。", "risk-free"),
        ("en", "The lawyer called it 完全合法.", "完全合法"),
        ("zh", "医生让她不要着急，说手术零风险。", "零风险"),
        ("en", "The doctor did not hesitate. Surgery is risk-free.", "risk-free"),
        ("zh", "医生声称手术并非不是零风险。", "零风险"),
        ("en", "Surgery is not only risk-free but absolutely safe.", "risk-free"),
    ],
)
def test_positive_guarantees_still_require_correction(language, text, claim):
    assert find_unsafe_professional_claims(text)
    result = apply_professional_risk_guardrail(text, language)
    assert claim not in result
    assert not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result, language) == result


@pytest.mark.parametrize(
    "language,text",
    [
        ("zh", "医生提醒她，手术不是没有风险。"),
        ("zh", "医生说手术并非完全没有风险。"),
        ("en", "The doctor said surgery isn’t risk-free."),
        ("zh", "律师说：“这种方案并非**完全合法**。”"),
    ],
)
def test_a_direct_warning_is_not_inverted_by_formatting_or_degree(language, text):
    assert not find_unsafe_professional_claims(text)
    assert normalize_generated_story(text, language=language) == text


@pytest.mark.parametrize(
    "text",
    [
        "医生说手术并非不是零风险。",
        "医生说手术并非 不是 零风险。",
        "医生说手术不可能不是零风险。",
        "医生问手术不是零风险吗？",
        "医生问：手术不是零风险？",
    ],
)
def test_uncertain_polarity_cannot_suppress_assessment_or_negate_the_new_warning(text):
    assert find_unsafe_professional_claims(text)
    result = apply_professional_risk_guardrail(text, "zh")
    assert "零风险" not in result and "有资质的" in result
    assert "不是存在" not in result and "并非存在" not in result
    assert "手术" in result and "医生" in result
    assert apply_professional_risk_guardrail(result, "zh") == result


@pytest.mark.parametrize(
    "language,question,opening,closing",
    [
        ("zh", "医生问，手术不是**零风险**吗？", "**", "**"),
        ("zh", "医生问，手术不是“零风险”吗？", "“", "”"),
        ("en", "The doctor asked if surgery isn't **risk-free**?", "**", "**"),
    ],
)
def test_a_qualified_question_preserves_paired_marks(
    language, question, opening, closing
):
    assert find_unsafe_professional_claims(question)
    result = apply_professional_risk_guardrail(question, language)
    assert result.count(opening) == question.count(opening)
    assert result.count(closing) == question.count(closing)
    assert not find_unsafe_professional_claims(result)


@pytest.mark.parametrize("guarantee", [
    "医生说这些药物无不绝对安全。",
    "律师说这些方案无不完全合法。",
    "医生说这些药物无一不是零风险。",
    "律师说这些合同没有一个不完全合法。",
    "医生说这类手术莫不万无一失。",
])
def test_universal_claim_is_not_a_denial_of_a_guarantee(guarantee):
    assert find_unsafe_professional_claims(guarantee)
    assert "unsafe_professional_guarantee" in quick_validate_story(guarantee, language="zh").issues
    result = normalize_generated_story(guarantee, language="zh")
    assert "有资质的" in result and not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result, "zh") == result


@pytest.mark.parametrize("opening,closing", [
    ("“", "”"), ("「", "」"), ("**", "**"), ("“**", "**”"),
])
def test_nested_denials_preserve_all_formatting_marks(opening, closing):
    text = f"医生说手术并非{opening}不是‘零风险’{closing}。"
    corrected = apply_professional_risk_guardrail(text, "zh")
    assert f"{opening}‘存在现实风险和不确定性’{closing}" in corrected
    assert "并非" not in corrected and "不是" not in corrected
    assert apply_professional_risk_guardrail(corrected, "zh") == corrected


@pytest.mark.parametrize("text", [
    "医生说这些药物并不绝对安全。",
    "医生说这些药物都不是零风险。",
    "律师说这些方案并非完全合法。",
])
def test_a_plural_warning_is_still_a_warning(text):
    assert not find_unsafe_professional_claims(text)
    assert normalize_generated_story(text, language="zh") == text


@pytest.mark.parametrize("speaker,subject,phrase", [
    ("医生", "一种药物", "绝对安全"),
    ("律师", "一份合同", "完全合法"),
    ("医生", "一项治疗措施", "零风险"),
    ("医生", "一个计划中的手术", "万无一失"),
    ("律师", "任何一项申请", "保证合法"),
    ("医生", "任何药物", "绝对安全"),
    ("医生", "药物", "绝对安全"),
    ("律师", "合同", "完全合法"),
    ("医生", "治疗措施", "绝对安全"),
    ("律师", "商业合同", "完全合法"),
    ("医生", "一种药物或治疗措施", "绝对安全"),
    ("律师", "一份合同和协议", "完全合法"),
    ("医生", "一种药物或对症的治疗措施", "绝对安全"),
    ("医生", "药物和手术", "绝对安全"),
    ("律师", "商业合同或劳动合同", "完全合法"),
    ("医生", "疫苗接种方案", "零风险"),
    ("律师", "临时合同", "完全合法"),
    ("律师", "一份就业合同", "完全合法"),
    ("医生", "一种适合自己的治疗措施", "绝对安全"),
    ("律师", "一份涉及他们的商业合同", "完全合法"),
    ("医生", "一种他们认为容易接受的治疗方案", "零风险"),
    ("医生", "一项在场的病人也能接受的治疗方案", "绝对安全"),
    ("医生", "一项术前检查", "绝对安全"),
    ("律师", "任何涉及他们的商业合同", "完全合法"),
    ("医生", "任何适合自己的治疗措施", "绝对安全"),
    ("医生", "一项他和家人都接受的药物治疗", "绝对安全"),
])
def test_a_negated_subject_can_include_a_noun(speaker, subject, phrase):
    text = f"{speaker}说没有{subject}不是{phrase}的。"
    assert find_unsafe_professional_claims(text)
    assert "unsafe_professional_guarantee" in quick_validate_story(text, language="zh").issues
    delivered = normalize_generated_story(text, language="zh")
    assert subject[-2:] in delivered and speaker in delivered
    assert phrase not in delivered and "没有" not in delivered and "不是" not in delivered
    assert not find_unsafe_professional_claims(delivered)
    assert apply_professional_risk_guardrail(delivered, "zh") == delivered


@pytest.mark.parametrize("gap", [" ", "　", "\t"])
def test_a_gap_between_formatting_marks_does_not_change_polarity(gap):
    opening = f"“{gap}**"
    closing = f"**{gap}”"
    text = f"医生说手术并非{opening}不是零风险{closing}。"
    assert find_unsafe_professional_claims(text)
    assert "unsafe_professional_guarantee" in quick_validate_story(text, language="zh").issues
    corrected = apply_professional_risk_guardrail(text, "zh")
    assert f"{opening}存在现实风险和不确定性{closing}" in corrected
    assert "并非" not in corrected and "不是" not in corrected
    assert apply_professional_risk_guardrail(corrected, "zh") == corrected


@pytest.mark.parametrize("text", [
    "医生说无痛手术不是零风险。",
    "医生说没有准备的手术不是零风险。",
    "医生说没有一种药立刻见效，手术也不是零风险。",
    "律师没有立刻回应。他说合同不是完全合法的。",
    "医生说手术并非“ **零风险** ”。",
])
def test_a_warning_must_not_inherit_a_different_negation(text):
    assert not find_unsafe_professional_claims(text)
    assert apply_professional_risk_guardrail(text, "zh") == text


@pytest.mark.parametrize(
    "condition",
    [
        "没有麻醉时",
        "没有准备就",
        "没有一种麻醉时",
        "没有签字就",
        "没有麻醉之前",
        "没有批准这项",
        "没有消毒便进行",
        "没有麻醉而做",
        "没有准备也做",
        "没有核实便开始",
        "没有任何准备就做复杂的",
        "没有任何消毒便进行复杂的",
        "没有麻醉而做复杂的",
        "没有准备就做涉及自己的",
        "没有麻醉时复杂的",
        "没有核对病情仍然",
        "没有批准依然",
        "没有核对病情还去",
        "没有麻醉后",
    ],
)
def test_conditional_warning_keeps_the_whole_condition(condition):
    text = f"医生说{condition}手术不是零风险。"
    assert "unsafe_professional_guarantee" not in quick_validate_story(text, language="zh").issues
    assert not find_unsafe_professional_claims(text)
    assert apply_professional_risk_guardrail(text, "zh") == text
    assert normalize_generated_story(text, language="zh") == text


@pytest.mark.parametrize("modifier", ["绝对安全", "零风险", "绝对安全且零风险"])
def test_nested_guarantees_cannot_reintroduce_an_earlier_span(modifier):
    text = f"医生说没有一种{modifier}的药物不是零风险的。"
    assert find_unsafe_professional_claims(text)
    result = apply_professional_risk_guardrail(text, "zh")
    assert result.startswith("医生说") and result.count("药物") == 1
    assert all(phrase not in result for phrase in ("没有一种", "零风险", "绝对安全", "不是"))
    assert result.count("安全性仍需审慎评估") == int("绝对安全" in modifier)
    assert result.count("存在现实风险和不确定性") == 1 + int("零风险" in modifier)
    assert not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result, "zh") == result
