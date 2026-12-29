"""The shared prose guard must preserve an explicit warning and qualify real guarantees."""

import json
from time import monotonic

import pytest

from config.feature_flags import FEATURE_DEFAULTS, reset_features, set_feature

from src.ai.professional_risk import (
    apply_professional_risk_guardrail,
    find_unsafe_professional_claims,
)
from src.ai.quick_validator import quick_validate_story
from src.ai.text_quality import normalize_generated_story

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def scoped_prose():
    set_feature("professional_claim_scope", True)
    try:
        yield
    finally:
        reset_features()


@pytest.mark.parametrize("warning,expected", [
    ("医生说手术不是零风险。", "warning"),
    ("医生说没有证据表明手术不是零风险。", "notice"),
    ("医生说没有任何疗效非常显著的治疗措施不是绝对安全的。", "correction"),
    ("The doctor said surgery is not risk-free.", "warning"),
    ("The doctor said surgery is risk-free.", "correction"),
    ("她走出大厅。", None),
])
def test_shadow_classification_never_affects_the_delivery_policy(warning, expected):
    from src.ai.story_policy import StoryCandidate
    from src.observability.story_policy_shadow import _Pair, _compare

    from src.game.world_projection_coverage import _pos_tokens

    assert _pos_tokens("治疗")
    assert FEATURE_DEFAULTS["professional_claim_scope"] is False
    set_feature("professional_claim_scope", False)
    raw = apply_professional_risk_guardrail(warning)
    old = find_unsafe_professional_claims(warning)
    candidate = StoryCandidate(warning, language="en" if warning.startswith("The") else "zh")
    pair = _Pair("daily", "quick", "reject", "unknown", "expert", candidate, monotonic() + 5)
    record = _compare(pair, 0)
    assert record["outcome"] == "compared"
    assert record.get("claim_scope") == expected
    assert warning not in json.dumps(record, ensure_ascii=False)
    assert bool(old) == bool(expected)
    assert find_unsafe_professional_claims(warning) == old
    assert apply_professional_risk_guardrail(warning) == raw
    if expected == "warning":
        assert raw != warning
        set_feature("professional_claim_scope", True)
        assert apply_professional_risk_guardrail(warning) == warning
        set_feature("professional_claim_scope", False)
        assert apply_professional_risk_guardrail(warning) == raw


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


@pytest.mark.parametrize(
    "text",
    [
        "医生说没有任何疗效非常显著的治疗措施不是绝对安全的。",
        "律师说没有任何对双方都适用的商业合同不是完全合法的。",
        "医生说没有任何医生和患者都认可的治疗不是零风险的。",
        "医生说没有任何临床上非常常见的药物不是绝对安全的。",
        "医生说没有医生推荐的手术不是零风险的。",
        "The doctor said there was no drug that was not absolutely safe.",
        "医生驳斥了这种说法：“手术并非零风险。”",
        "手术并非几乎没有，零风险。",
    ],
)
def test_unresolved_polarity_and_universal_guarantees_still_require_review(text):
    assert find_unsafe_professional_claims(text)
    fixed = apply_professional_risk_guardrail(text)
    assert not find_unsafe_professional_claims(fixed)
    assert apply_professional_risk_guardrail(fixed) == fixed
    assert "不是存在" not in fixed and "not subject to real risks" not in fixed


@pytest.mark.parametrize(
    "text",
    [
        "医生说没有麻醉但进行手术不是零风险。",
        "医生说没有消毒并进行手术不是零风险。",
        "医生说没有任何准备就做复杂的手术不是零风险。",
        "医生说没有任何准备便进行需要麻醉的手术不是零风险。",
        "律师说没有核实就签订合同不是完全合法的。",
        "没有律师说合同不是完全合法的。",
        "没有医生否认药物不是绝对安全。",
        "The doctor said surgery is not guaranteed safe.",
    ],
)
def test_earlier_actions_do_not_reverse_a_separate_warning(text):
    assert not find_unsafe_professional_claims(text)
    assert apply_professional_risk_guardrail(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "医生认为没有任何联合使用的降压药物不是绝对安全。",
        "律师说，没有任何经备案并公示过的公司章程不是完全合法的。",
        "医生说没有任何适合儿童又便于携带的药物不是绝对安全的。",
        "医生说没有任何患者使用并认可的器械不是绝对安全的。",
        "医生说没有任何通过审批并取得认证的医疗器械不是绝对安全的。",
    ],
)
def test_a_relative_clause_can_contain_actions_without_breaking_the_guarantee(text):
    assert find_unsafe_professional_claims(text)
    result = normalize_generated_story(text, language="zh")
    assert text.partition("任何")[2].partition("不是")[0] in result
    assert not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result) == result


@pytest.mark.parametrize(
    "text",
    [
        "医生说没有任何证据表明手术不是零风险的。",
        "医生说没有证据表明手术不是零风险。",
        "医生说没有数据表示手术不是零风险的。",
        "医生驳斥了这种说法：“手术并非零风险。”",
        "没有医生参与的手术不是零风险的。",
    ],
)
def test_unresolved_negation_keeps_the_entire_statement_and_the_review_together(text):
    assert find_unsafe_professional_claims(text)
    result = normalize_generated_story(text, language="zh")
    assert result.endswith(text)
    reminder = result[: -len(text)]
    assert "有资质的医疗专业人士" in reminder
    assert not find_unsafe_professional_claims(result)
    assert normalize_generated_story(result, language="zh") == result
    assert "unsafe_professional_guarantee" not in quick_validate_story(result, language="zh").issues
    for damaged in (result[1:], reminder[:-1] + text, reminder + "她离开了。" + text):
        assert find_unsafe_professional_claims(damaged)
        assert (
            "unsafe_professional_guarantee" in quick_validate_story(damaged, language="zh").issues
        )
    for unsafe in ("医生说手术绝对安全。", "医生说没有一种手术不是零风险的。"):
        assert find_unsafe_professional_claims(reminder + unsafe)
        assert find_unsafe_professional_claims(reminder + text[:-1] + "，但她坚持" + unsafe)


@pytest.mark.parametrize(
    "statement",
    [
        "谣言：手术不是零风险。",
        "没有医生参与的手术不是零风险的。",
        "没有律师推荐的安排不是完全合法的。",
    ],
)
def test_an_incomplete_review_does_not_disarm_the_claim(statement):
    guarded = apply_professional_risk_guardrail(statement)
    assert guarded.endswith(statement) and guarded != statement
    notice = guarded[: -len(statement)]
    for i in range(len(notice)):
        assert find_unsafe_professional_claims(notice[:i] + notice[i + 1 :] + statement)
        assert find_unsafe_professional_claims(notice[:i] + statement)
        assert find_unsafe_professional_claims(notice[i + 1 :] + statement)


@pytest.mark.parametrize("topic", ["心脏搭桥手术", "膝关节置换手术", "神经修复手术"])
def test_a_compound_without_a_terminal_particle_is_not_a_reporting_exemption(topic):
    claim = f"医生说没有{topic}不是零风险。"
    assert find_unsafe_professional_claims(claim)
    result = apply_professional_risk_guardrail(claim)
    assert "有资质的" in result and topic in result
    assert not find_unsafe_professional_claims(result)


def test_review_and_a_positive_claim_can_begin_at_the_same_offset():
    context = "医生说没有任何证据表明手术不是零风险的。"
    raw = "绝对安全，" + context
    guarded = apply_professional_risk_guardrail(raw)
    assert guarded.endswith(context) and "绝对安全" not in guarded
    assert "有资质的医疗专业人士" in guarded
    assert not find_unsafe_professional_claims(guarded)
    assert apply_professional_risk_guardrail(guarded) == guarded


@pytest.mark.parametrize(
    "language, text",
    [
        ("zh", "医生说：没有一种手术是零风险的。"),
        ("zh", "医生说：没有哪种药物是绝对安全的。"),
        ("zh", "医生说没有任何治疗是零风险的。"),
        ("zh", "医生说没有任何一种手术是无风险的。"),
        ("en", "No surgery is risk-free."),
        ("en", "The doctor said no medicine is absolutely safe."),
        ("en", "No drug is risk-free."),
    ],
)
def test_an_explicit_negative_subject_denies_the_copular_guarantee(language, text):
    assert not find_unsafe_professional_claims(text)
    assert apply_professional_risk_guardrail(text, language) == text
    assert normalize_generated_story(text, language=language) == text
    assert "unsafe_professional_guarantee" not in quick_validate_story(text, language=language).issues


@pytest.mark.parametrize(
    "text",
    [
        "医生说没有麻醉的手术是零风险的。",
        "医生说没有任何防护的手术是零风险的。",
        "医生说没有任何手术不是零风险的。",
        "没有一种手术是零风险的，但药物绝对安全。",
        "No doubt surgery is risk-free.",
        "No surgery is risk-free, but this medication is absolutely safe.",
        "The clinician said no therapy was not risk-free.",
    ],
)
def test_a_negative_subject_cannot_hide_another_guarantee(text):
    assert find_unsafe_professional_claims(text)
    guarded = apply_professional_risk_guardrail(text)
    assert not find_unsafe_professional_claims(guarded)
    assert "有资质的" in guarded or "qualified" in guarded
    assert apply_professional_risk_guardrail(guarded) == guarded


@pytest.mark.parametrize("text", [
    "医生说没有任何经过三家医院先后共同评估并在不同人群中长期随访后确认有效的治疗措施不是绝对安全的。",
    "律师说，没有任何双方协商后签署的劳动合同不是完全合法的。",
    "The doctor said no major surgery is not risk-free.",
    "The doctor said no emergency surgery is not risk-free.",
])
def test_uncertain_scope_cannot_authorize_a_guarantee(text):
    assert find_unsafe_professional_claims(text)
    result = apply_professional_risk_guardrail(text)
    assert not find_unsafe_professional_claims(result)
    assert apply_professional_risk_guardrail(result) == result
    if result.endswith(text):
        assert "不能作为专业保证" in result or "not a professional guarantee" in result
    else:
        assert "exempt from professional assessment" in result or "有资质的" in result


def test_cold_comparison_keeps_the_legacy_decision_without_loading_a_dictionary():
    import subprocess
    import sys

    subprocess.run([sys.executable, "-B", "-c", """
from time import monotonic
from src.ai.story_policy import StoryCandidate
from src.observability.story_policy_shadow import _compare, _Pair
from src.game import world_projection_coverage as coverage
from config.feature_flags import set_feature
set_feature("professional_claim_scope", False)
assert coverage._pos_tagger is None
pair = _Pair("daily", "quick", "reject", "other", "fast",
             StoryCandidate("医生说没有麻醉但进行手术不是零风险。", "zh"), monotonic()+5)
report = _compare(pair, 0)
assert report["outcome"] == "compared" and report["reason"] == "safety"
assert "claim_scope" not in report and coverage._pos_tagger is None
assert coverage._pos_tokens("手术")
report = _compare(pair, 0)
assert report["outcome"] == "compared" and report["claim_scope"] == "warning"
"""], check=True, timeout=15)


def test_an_indirect_english_negative_keeps_its_attribution_inside_the_notice():
    original = "The doctor said no one thought the surgery was not risk-free."
    result = apply_professional_risk_guardrail(original)
    assert result.endswith(original) and "not a professional guarantee" in result
    assert not find_unsafe_professional_claims(result)
    assert find_unsafe_professional_claims(result[1:])
    assert apply_professional_risk_guardrail(result) == result


@pytest.mark.parametrize("blank", [" ", "  ", "\t", "\u3000", "\n"])
def test_a_notice_preserves_the_boundary_with_the_previous_sentence(blank):
    heading = "She closed the door." + blank
    claim = "The doctor said no major surgery is not risk-free."
    original = heading + claim
    assert find_unsafe_professional_claims(original) == [claim]
    text = apply_professional_risk_guardrail(original)
    assert text.startswith(heading + "(This unverified")
    assert text.endswith(claim) and text.count("professional guarantee") == 1
    assert not find_unsafe_professional_claims(text)
    assert apply_professional_risk_guardrail(text) == text


@pytest.mark.parametrize("text", [
    "医生说没有任何患者立即开始服用的药物不是绝对安全的。",
    "医生说没有任何住院患者立即开始服用的药物不是绝对安全的。",
    "医生说没有任何病房里的患者立即开始服用的药物不是绝对安全的。",
    "医生说没有任何患者本人立即开始服用的药物不是绝对安全的。",
    "医生说没有任何需要治疗的病人立即开始长期服用的药物不是绝对安全的。",
    "律师说没有任何有关部门立即开始执行的条款不是完全合法的。",
    "医生说没有任何患者立即开始长期服用的药物不是绝对安全的。",
    "律师说没有任何企业立即开始执行的条款不是完全合法的。",
    "律师说没有任何他马上决定执行的合同不是完全合法的。",
])
def test_a_modifier_with_an_actor_is_not_a_separate_condition(text):
    from src.ai.professional_risk import shadow_claim_action

    assert find_unsafe_professional_claims(text)
    assert "unsafe_professional_guarantee" in quick_validate_story(text, language="zh").issues
    assert shadow_claim_action(text) in {"notice", "correction"}
    corrected = normalize_generated_story(text, language="zh")
    assert text.partition("任何")[2].partition("不是")[0] in corrected
    assert not find_unsafe_professional_claims(corrected)
    assert normalize_generated_story(corrected, language="zh") == corrected
