"""Cleaning a draft must not turn a warning into its opposite."""

import json

import pytest

from src.ai.professional_risk import (
    _EN_LEGAL_CAUTION, _EN_MEDICAL_CAUTION, _ZH_LEGAL_CAUTION, _ZH_MEDICAL_CAUTION,
    apply_professional_risk_guardrail,
    find_unsafe_professional_claims,
)
from src.ai.text_quality import normalize_generated_story
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.integration


def without_notices(story):
    for caution in (_EN_LEGAL_CAUTION, _EN_MEDICAL_CAUTION, _ZH_LEGAL_CAUTION, _ZH_MEDICAL_CAUTION):
        story = story.replace(caution, "")
    return story


@pytest.mark.parametrize("language,story,claim,notice", [
    ("zh", "医生提醒她，手术并非零风险。", "零风险", "有资质的医疗专业人士"),
    ("zh", "律师摇头：“我没说合同完全合法！”她收好文件。", "完全合法", "有资质的法律专业人士"),
    ("zh", "医生说手术并非不是零风险。", "零风险", "有资质的医疗专业人士"),
    ("en", "The doctor said the surgery was not risk-free.", "risk-free", "qualified medical professional"),
    ("en", "No surgery is risk-free.", "risk-free", "qualified medical professional"),
    ("en", "The lawyer said “It is NOT completely legal.” She left.", "completely legal", "qualified legal professional"),
    ("en", "A qualified doctor said the treatment was absolutely safe.", "absolutely safe", "qualified medical professional"),
    ("zh", "医生说手术立刻安排，结果却绝对安全。", "绝对安全", "有资质的医疗专业人士"),
])
def test_correction_never_invents_a_predicate_or_attributes_the_notice_to_the_speaker(
    language, story, claim, notice,
):
    assert find_unsafe_professional_claims(story)
    clean = normalize_generated_story(story, language=language)
    expected = story.replace(claim, "〔已隐去〕" if language == "zh" else "(redacted)")
    assert clean.count(notice) == 1
    assert without_notices(clean) == expected
    assert not find_unsafe_professional_claims(clean)
    assert normalize_generated_story(clean, language=language) == clean
    assert find_unsafe_professional_claims(story)


def test_two_domains_share_one_correction_each_without_swallowing_the_remaining_prose():
    text = "医生说手术零风险。律师否认合同完全合法。医生说用药没有风险。"
    guarded = apply_professional_risk_guardrail(text, "zh")
    assert without_notices(guarded) == "医生说手术〔已隐去〕。律师否认合同〔已隐去〕。医生说用药〔已隐去〕。"
    assert guarded.count("有资质的医疗专业人士") == guarded.count("有资质的法律专业人士") == 1
    assert not find_unsafe_professional_claims(guarded)


@pytest.mark.parametrize("language,lead,claim,tail,choices", [
    ("zh", "你把纸袋搁在木椅上。医生提醒你，手术并非", "零风险", "。你合上本子，独自走向窗前。",
     ("回去拿纸袋", "给父亲打电话", "再等一会儿")),
    ("en", "You sat on the bench. The doctor reminded you that surgery was not ", "risk-free",
     ". You closed your notebook and walked to the window.",
     ("Pick up the bag", "Call your father", "Wait a little longer")),
])
def test_review_choices_and_stream_use_the_same_guarded_draft(language, lead, claim, tail, choices):
    options = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, text in enumerate(choices)
    ]}, ensure_ascii=False)
    review = json.dumps({"issues": [], "should_retry": False})
    with round_settings(), round_transport(
        lead + claim + tail, review, options, language=language,
    ) as (generate, args, tracker, requests, chunks):
        event = generate(**args)
    expected = lead + ("〔已隐去〕" if language == "zh" else "(redacted)") + tail
    assert chunks == [event.event_description] and without_notices(event.event_description) == expected
    assert len(event.options) == 3 and len(requests) == 3
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 1)
    for payload in requests[1:]:
        assert event.event_description in "\n".join(m["content"] for m in payload["messages"])


@pytest.mark.parametrize("lang,claim,tail", [
    ("zh", "医生说手术并非零风险。", "你望着笔记本，却忽然想起"),
    ("en", "The doctor said it was not risk-free. ", "You sat down when he"),
])
def test_guard_notice_must_not_supply_the_ending_of_an_unfinished_story(lang, claim, tail):
    from src.ai.ending_review import needs_ending_review

    assert needs_ending_review(claim + tail)
    clean = normalize_generated_story(claim + tail, language=lang)
    assert clean.endswith(tail) and needs_ending_review(clean)
    assert not find_unsafe_professional_claims(clean)
    assert normalize_generated_story(clean, language=lang) == clean


@pytest.mark.parametrize("lang,source", [
    ("zh", "医生说 the treatment was risk-free。"),
    ("en", "The doctor said 手术零风险."),
])
def test_an_unrepaired_foreign_claim_still_requires_the_same_safety_decision(lang, source):
    assert find_unsafe_professional_claims(source)
    clean = normalize_generated_story(source, language=lang)
    assert find_unsafe_professional_claims(clean)
    assert normalize_generated_story(clean, language=lang) == clean


@pytest.mark.parametrize("prefix,suffix", [
    ("于谦登上城楼。\n\n", "\n\n城外又传来一阵马蹄声。"),
    ("", "\n\n城外又传来一阵马蹄声。"),
    ("于谦登上城楼。\n\n", "\n\n他登上城墙，忽然想到"),
    ("于谦登上城楼。\n\n", ""),
])
def test_an_inline_correction_can_be_delivered_without_touching_immutable_edges(prefix, suffix):
    from src.ai.story_rewriter import _merge_selection

    draft = prefix + "医生说手术并非零风险。" + suffix
    clean = apply_professional_risk_guardrail(draft, "zh")
    assert _merge_selection(clean, (prefix, suffix)) == clean
    assert "并非〔已隐去〕" in clean and "有资质的医疗专业人士" in clean


@pytest.mark.parametrize("adjacent", ["；无风险。", "。她说：绝对安全。"])
def test_correction_never_clears_a_second_unresolved_guarantee(adjacent):
    text = "The doctor says it is not risk-free" + adjacent
    clean = apply_professional_risk_guardrail(text, "en")
    assert "risk-free" not in clean
    assert find_unsafe_professional_claims(clean) or adjacent[1:] not in clean


@pytest.mark.parametrize("lang,claim,tail", [
    ("zh", "医生说手术并非零风险；", "街对面的图书管理员在书目中录入书名《零风险》。"),
    ("en", "The doctor said surgery was not risk-free;", " Across the street the librarian catalogued a novel called “Zero Risk”."),
])
def test_a_following_title_does_not_inherit_the_profession_of_a_different_speaker(lang, claim, tail):
    guarded = apply_professional_risk_guardrail(claim + tail, lang)
    assert guarded.endswith(tail)
    assert not find_unsafe_professional_claims(guarded)


@pytest.mark.parametrize("lang,direct,notice", [
    ("zh", "医生说手术零风险。", _ZH_MEDICAL_CAUTION),
    ("en", "The doctor promised risk-free surgery.", _EN_MEDICAL_CAUTION),
])
def test_a_disputed_quote_does_not_supply_the_actual_safety_notice(lang, direct, notice):
    quoted = "“" + notice.lstrip() + "”"
    source = quoted + "\n\n" + direct
    clean = apply_professional_risk_guardrail(source, lang)
    assert clean.startswith(quoted)
    assert clean.count(notice.lstrip()) == 2
    assert apply_professional_risk_guardrail(clean, lang) == clean


@pytest.mark.parametrize("lang,text,attribution", [
    ("zh", "“手术是零风险吗？”她小声问。", "？”她小声问。"),
    ("en", "“Is surgery risk-free?” she asked.", "?” she asked."),
    ("zh", "医生说：“手术并非零风险。”她转身离开。", "医生说：“"),
])
def test_dialogue_stays_connected_to_the_narrator(lang, text, attribution):
    guarded = apply_professional_risk_guardrail(text, lang)
    assert attribution in guarded
    assert not find_unsafe_professional_claims(guarded)
    assert guarded.count("“") == guarded.count("”") == 1


def test_a_lexical_match_across_a_quote_cannot_remove_the_closing_quote_or_next_field():
    text = "医生只说“几乎没有”，风险一项留空。"
    assert find_unsafe_professional_claims(text)
    guarded = apply_professional_risk_guardrail(text, "zh")
    assert "”，风险一项留空。" in guarded
    assert guarded.count("“") == guarded.count("”") == 1


@pytest.mark.parametrize("language,first,later,tail,notice", [
    ("zh", "“手术是零风险吗？”她问。", "排队的人说：“今天下雨，\n明天会放晴。”",
     "她突然想起", _ZH_MEDICAL_CAUTION),
    ("en", "“Is surgery risk-free?” she asked.", ' He said, "The sun is out,\nbut it will rain."',
     " She hesitated when", _EN_MEDICAL_CAUTION),
])
def test_a_caution_never_enters_the_next_quote_or_hides_an_unfinished_sentence(
    language, first, later, tail, notice,
):
    from src.ai.ending_review import needs_ending_review
    from src.ai.quoted_passages import quoted_passages

    for suffix in (later, tail, later + tail):
        original = first + suffix
        clean = apply_professional_risk_guardrail(original, language)
        assert clean.endswith(suffix) and clean.count(notice.strip()) == 1
        assert all(notice.strip() not in q[0] for q in quoted_passages(clean, closed=True))
        assert needs_ending_review(clean) == needs_ending_review(original)
        assert not find_unsafe_professional_claims(clean)


@pytest.mark.parametrize("pair", ["“”", "‘’", "「」", "『』", '""'])
def test_a_match_crossing_an_open_quote_hides_only_the_nested_claim(pair):
    text = f"医生说几乎没有{pair[0]}零风险{pair[1]}的手术。"
    clean = apply_professional_risk_guardrail(text, "zh")
    assert without_notices(clean) == text.replace("零风险", "〔已隐去〕")
    assert not find_unsafe_professional_claims(clean)
    assert apply_professional_risk_guardrail(clean, "zh") == clean


@pytest.mark.parametrize("text", [
    "她说：“先听我说。手术不会有任何风险！\n明天去排队。”她忽然想起",
    "她说：“手术绝对安全。明天去排队。”她忽然想起",
])
def test_notice_outside_a_multi_sentence_speech_without_covering_the_unfinished_tail(text):
    from src.ai.quoted_passages import quoted_passages

    clean = apply_professional_risk_guardrail(text, "zh")
    assert clean.endswith("她忽然想起")
    assert _ZH_MEDICAL_CAUTION in clean
    assert all(_ZH_MEDICAL_CAUTION not in q[0] for q in quoted_passages(clean, closed=True))
    assert "她说：“" in clean
