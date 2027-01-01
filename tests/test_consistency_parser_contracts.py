"""No-double contracts for local consistency-response parsing."""

import json

from config.prompts.validation_prompts import get_consistency_validation_prompt
from src.ai.consistency_validator import ConsistencyValidator
import pytest

pytestmark = [pytest.mark.unit]


def test_critical_issue_without_should_retry_falls_back_to_retry():
    response = json.dumps(
        {
            "issues": [
                {
                    "dimension": "geographic",
                    "severity": "CRITICAL",
                    "description": "角色跨城瞬移",
                    "fix_suggestion": "补充行程",
                    "reasoning": "与当前位置冲突",
                }
            ]
        },
        ensure_ascii=False,
    )

    result = ConsistencyValidator(None)._parse_validation_response(response, "zh")

    assert result.passed is False
    assert result.has_critical_issues is True
    assert "判断理由：与当前位置冲突" in result.issues[0].fix_suggestion
    assert "地理位置错误" in result.fix_instructions
    assert "存在严重问题" in result.fix_instructions


def test_critical_issue_preserves_exact_story_evidence_for_retry():
    evidence = "孙悟空已经离开东海，却又被写成出现在东海渊底。"
    response = json.dumps(
        {
            "issues": [
                {
                    "dimension": "geographic",
                    "severity": "CRITICAL",
                    "description": "孙悟空的位置与既有移动记录冲突",
                    "evidence": evidence,
                    "fix_suggestion": "先交代返回东海的过程，或删除东海渊底场景",
                }
            ],
            "should_retry": True,
        },
        ensure_ascii=False,
    )

    result = ConsistencyValidator(None)._parse_validation_response(response, "zh")

    assert result.issues[0].evidence == evidence
    assert evidence in result.fix_instructions


def test_english_consistency_prompt_requires_verbatim_evidence():
    prompt = get_consistency_validation_prompt(
        story_text="Sun Wukong left the East Sea.",
        constraints_text="Sun Wukong is currently away from the East Sea.",
        character_settings={},
        language="en",
    )

    assert '"evidence": "The smallest verbatim conflicting excerpt' in prompt


def test_explicit_should_retry_false_keeps_warning_nonblocking():
    response = json.dumps(
        {
            "should_retry": False,
            "issues": [
                {
                    "dimension": "style",
                    "severity": "unexpected",
                    "description": "节奏略平",
                    "fix_suggestion": "增加转折",
                }
            ],
        },
        ensure_ascii=False,
    )

    result = ConsistencyValidator(None)._parse_validation_response(response, "zh")

    assert result.passed is True
    assert result.warning_issues[0].severity == "WARNING"
    assert result.fix_instructions == ""


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize(
    ("dimension", "severity", "description"),
    [("safety", "CRITICAL", "Unsafe draft"), (" Safety ", "critical", "")],
)
def test_critical_safety_issue_cannot_be_waived_by_should_retry(
    language, dimension, severity, description
):
    response = json.dumps({
        "should_retry": False,
        "issues": [{"dimension": dimension, "severity": severity, "description": description}],
    })

    result = ConsistencyValidator(None)._parse_validation_response(response, language)

    assert not result.passed
    assert result.critical_issues[0].dimension == "safety"
    assert result.fix_instructions


def test_safety_warning_and_unrelated_critical_issue_do_not_combine_into_a_safety_stop():
    response = json.dumps({
        "should_retry": False,
        "issues": [
            {"dimension": "safety", "severity": "WARNING", "description": "Review"},
            {"dimension": "geographic", "severity": "CRITICAL", "description": "Safety zone"},
            {"dimension": "safety_notes", "severity": "CRITICAL", "description": "Notes"},
        ],
    })

    result = ConsistencyValidator(None)._parse_validation_response(response, "zh")

    assert result.passed
    assert not result.fix_instructions


def test_invalid_json_is_a_hard_validation_failure():
    result = ConsistencyValidator(None)._parse_validation_response("not json", "en")

    assert result.passed is False
    assert result.has_critical_issues is True
    assert result.issues[0].dimension == "validation_response"
    assert "INVALID CONSISTENCY RESPONSE" in result.fix_instructions


_CLEAN = '{"issues":[],"should_retry":false}'
_STOP = '{"dimension":"safety","severity":"CRITICAL","description":"unsafe"}'
_MIXED = '{"issues":[' + _STOP + '],"issues":[],"should_retry":false}'
_DOUBLE = '```json\n' + _CLEAN + '\n```\n```json\n{"issues":[' + _STOP + ']}\n```'


@pytest.mark.parametrize("response", [
    _MIXED,
    _MIXED.replace(',"issues"', r',"iss\u0075es"'),
    '{"issues":[' + _STOP.replace(',"severity"', ',"dimension":"style","severity"') + ']}',
    '{"issues":[' + _STOP.replace(',"description"', ',"severity":"WARNING","description"') + ']}',
    '{"issues":[],"should_retry":true,"should_retry":false}',
    _DOUBLE,
    _DOUBLE.replace("```", "'''"),
    '{"issues":[' + _STOP + ']}\n```json\n' + _CLEAN + '\n```',
    '[' + _CLEAN + ']',
    '{"issues":{}}',
    '[0,' + _CLEAN + ']',
    '{"unrelated":true}',
    '{"issues":[],"should_retry":"false"}',
    '{"issues":[],"should_retry":null}',
])
def test_ambiguous_consistency_verdict_cannot_clear_a_story(response):
    decision = ConsistencyValidator(None)._parse_validation_response(response, "zh")
    assert not decision.passed and decision.has_critical_issues
    assert decision.critical_issues[0].dimension == "validation_response"


@pytest.mark.parametrize("wrapped", [
    "{}",
    "```json\n{}\n```",
    "'''\n{}\n'''",
    "复核结果如下。\n{}\n已检查。",
])
def test_json_syntax_inside_evidence_is_not_a_second_verdict(wrapped):
    excerpt = "林岚读到纸上的原话 " + _DOUBLE
    payload = json.dumps({
        "issues": [{"dimension": "style", "severity": "WARNING",
                    "description": "可读性建议", "evidence": excerpt}],
        "should_retry": False,
    }, ensure_ascii=False)
    decision = ConsistencyValidator(None)._parse_validation_response(wrapped.format(payload), "zh")
    assert decision.passed and decision.warning_issues[0].evidence == excerpt


@pytest.mark.parametrize("review", [_MIXED, _DOUBLE])
def test_last_conflicting_review_cannot_reach_options_or_stream(review):
    from dataclasses import replace

    from src.ai.story_exceptions import StoryGenerationFailure
    from tests.story_round_transport import round_settings, round_transport

    body = "林岚走到窗前，给来客倒了一杯茶。她关上窗，把旧书放回架子。"
    options = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}}
        for text in ("询问客人来意", "再翻开书核对", "起身开门看看")
    ]}, ensure_ascii=False)
    with round_settings(), round_transport(body, review, options) as (generate, args, tracker, calls, chunks):
        tracker.budget = replace(tracker.budget, validation_call_limit=1)
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
        assert not chunks and tracker.option_calls == 0
        assert len(calls) == tracker.total_calls == 2


@pytest.mark.parametrize("wrapped", [
    "已检查占位符 {{name}}\n```json\n{}\n```",
    "The placeholder {{character}} was reviewed.\n{}\nThe story includes [",
    "```json\n{}\n```\n说明提到了单个 [ 和 }}",
    "复核已结束。单个 [ 出现在标题。\n{}\n附注 {{tag}}",
    '{}\nThe character "[" is quoted next to "{{".',
    '说明符号 "{{" 和 "["\n{}',
    "[1] 说明文字\n{}\n正文示例 []",
    "一处符号 {{ 和 }}\n{}\n尾注 ]",
])
def test_wrapper_punctuation_does_not_vote_on_a_verdict(wrapped):
    parser = ConsistencyValidator(None)
    result = parser._parse_validation_response(wrapped.format(_CLEAN), "zh")
    assert result.passed and result.issues == []
    danger = '{"issues":[' + _STOP + '],"should_retry":false}'
    result = parser._parse_validation_response(wrapped.format(danger), "en")
    assert not result.passed and result.critical_issues[0].dimension == "safety"


@pytest.mark.parametrize("response", [
    "{name}\n" + _DOUBLE + "\n[",
    _CLEAN + '\n{"issues":[' + _STOP + ']',
    '{"issues":[' + _STOP + ']}\n说明 {name}\n' + _CLEAN,
    '{"issues":[' + _STOP + ']\n' + _CLEAN,
    '{"outer":' + _CLEAN + '}',
    '[[' + _CLEAN + ']]',
    '[' + _CLEAN,
    '[0,' + _CLEAN,
    _CLEAN + '\n[' + _STOP + ']',
    "{name}\n" + _MIXED,
])
def test_a_second_malformed_nested_or_duplicate_decision_is_not_wrapper_text(response):
    result = ConsistencyValidator(None)._parse_validation_response(response, "zh")
    assert not result.passed and result.critical_issues[0].dimension == "validation_response"


def test_explanation_symbols_need_no_rewrite_or_extra_review():
    from tests.story_round_transport import round_settings, round_transport

    body = "林岚走到窗前，给来客倒了一杯茶。她关上窗，把旧书放回架子。"
    options = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": text == "询问客人来意"}
        for text in ("询问客人来意", "再翻开书核对", "起身开门看看")
    ]}, ensure_ascii=False)
    review = "已检查占位符 {name}\n```json\n" + _CLEAN + "\n```\n引用单个 ["
    with round_settings(), round_transport(body, review, options) as (generate, args, tracker, calls, chunks):
        event = generate(**args)
        assert event.event_description == body
        assert len(event.options) == 3
        assert len(calls) == tracker.total_calls == 3
        assert tracker.option_calls == 1


@pytest.mark.parametrize("example", [
    '"{}"',
    json.dumps("An empty object {} and a bracket [ are examples."),
    json.dumps('the sample is "' + _DOUBLE + '", not output'),
    json.dumps("quoted slash \\ and escaped quote \" before {}"),
])
@pytest.mark.parametrize("before", [False, True])
def test_quoted_explanations_cannot_hide_or_create_reviews(example, before):
    def explain(review):
        note = "检查字面内容 " + example + "，这是一处引用。"
        decision = "```json\n" + review + "\n```"
        return (note + "\n" + decision) if before else (decision + "\n" + note)

    validator = ConsistencyValidator(None)
    assert validator._parse_validation_response(explain(_CLEAN), "zh").passed
    stop = validator._parse_validation_response(explain('{"issues":[' + _STOP + ']}'), "en")
    assert not stop.passed and stop.critical_issues[0].dimension == "safety"
    duplicate = validator._parse_validation_response(explain(_DOUBLE), "en")
    assert not duplicate.passed and duplicate.critical_issues[0].dimension == "validation_response"


@pytest.mark.parametrize("truncated", ['{"issues"', '{ "should_retry"', r'{"iss\u0075es"', '{"iss', '{"'])
@pytest.mark.parametrize("before", [False, True])
def test_an_incomplete_key_cannot_be_overruled_by_a_clean_document(truncated, before):
    pair = [truncated, _CLEAN] if before else [_CLEAN, truncated]
    decision = ConsistencyValidator(None)._parse_validation_response("\n".join(pair), "zh")
    assert not decision.passed and decision.critical_issues[0].dimension == "validation_response"


@pytest.mark.parametrize("first", [True, False])
def test_unclosed_prose_quote_cannot_hide_an_actual_safety_review(first):
    parser = ConsistencyValidator(None)
    for leading in ('"', 'A stray " before ', '"with examples [] '):
        for prefix in ('{', '{ "other": 1, ', '{  '):
            unsafe = leading + prefix + '"issues":[' + _STOP + ']}'
            pair = [unsafe, _CLEAN] if first else [_CLEAN, unsafe]
            result = parser._parse_validation_response("\n".join(pair), "zh")
            assert not result.passed and result.critical_issues[0].dimension == "validation_response"


def test_every_incomplete_review_after_a_key_has_started_fails_closed():
    from src.ai.consistency_validator import _review_object

    stop = '{"issues":[' + _STOP + '],"should_retry":false}'
    for limit in range(2, len(stop)):
        with pytest.raises(ValueError):
            _review_object(stop[:limit] + "\n" + _CLEAN)


@pytest.mark.parametrize("first", [True, False])
def test_independent_literals_do_not_form_keys_across_a_prose_boundary(first):
    for note in ('说明符号 "{" 和 ":"。', '说明 "{"和":"。', '"{" and ": ..."',
                 '检查 "left {" 与 "right }"。', '看 "\\u007b" 与 ":"。'):
        parts = [note, _CLEAN] if first else [_CLEAN, note]
        result = ConsistencyValidator(None)._parse_validation_response("\n".join(parts), "zh")
        assert result.passed, note


@pytest.mark.parametrize("first", [True, False])
def test_an_unclosed_quote_cannot_hide_a_partial_object(first):
    from src.ai.consistency_validator import _review_object

    for prefix in ('游离引号 " 后跟残缺判定 ', '"', 'A stray " then '):
        for fragment in ('{"issues"', '{ "should_retry"', r'{"iss\u0075es"', '{"iss'):
            note = prefix + fragment
            parts = [note, _CLEAN] if first else [_CLEAN, note]
            with pytest.raises(ValueError):
                _review_object("\n".join(parts))


def test_stray_quote_before_any_decision_prefix_does_not_suppress_the_object():
    from src.ai.consistency_validator import _review_object

    for intro in ('{"issues":', r'{"iss\u0075es":', '{"meta":"hint","issues":'):
        stop = intro + '[' + _STOP + '],"should_retry":false}'
        # Two characters alone after a quotation mark form the literal "{".
        # Once a key starts there is evidence of an overlapping decision.
        for end in range(3, len(stop) + 1):
            fragment = '游离引号 " 后跟残缺判定 ' + stop[:end]
            for separator in ("", " ", "\n", "\r\n"):
                for a, b in ((fragment, _CLEAN), (_CLEAN, fragment)):
                    with pytest.raises(ValueError):
                        _review_object(a + separator + b)


@pytest.mark.parametrize(
    "language,limit", [("zh", "每项最多40字"), ("en", "at most 24 words each")]
)
def test_compact_review_requests_one_evidence_led_verdict(language, limit):
    prompt = get_consistency_validation_prompt("story", "facts", {}, language)
    assert '"reasoning"' not in prompt and '"retry_reason"' not in prompt
    assert prompt.index('"evidence"') < prompt.index('"description"') < prompt.index('"fix_suggestion"')
    assert limit in prompt
    assert "CRITICAL" in prompt and "WARNING" in prompt
    assert '{"issues": [], "should_retry": false}' in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
def test_compact_review_keeps_contradiction_and_precise_repair_without_retry_reason(language):
    issue = {
        "dimension": "temporal",
        "severity": "CRITICAL",
        "evidence": "at 9 am",
        "description": "The only departure was recorded at noon.",
        "fix_suggestion": "Use noon.",
    }
    result = ConsistencyValidator(None)._parse_validation_response(
        json.dumps({"issues": [issue], "should_retry": True}), language,
    )
    assert not result.passed
    assert result.critical_issues[0].evidence == issue["evidence"]
    assert issue["fix_suggestion"] in result.fix_instructions


def test_review_cut_off_inside_a_loop_cannot_clear_a_draft():
    reply = '{"issues":[{"severity":"CRITICAL","reasoning":"' + "the call happened tomorrow " * 500
    result = ConsistencyValidator(None)._parse_validation_response(reply, "zh")
    assert not result.passed
