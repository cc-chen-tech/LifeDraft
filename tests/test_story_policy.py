"""Contract for decisions on one immutable candidate, independent of its producer."""

from dataclasses import FrozenInstanceError, replace

import pytest

from src.ai.budgets import resolve_narrative_budget
from src.ai.ending_review import needs_ending_review

pytestmark = pytest.mark.unit


def decide(text, language="zh", **context):
    from src.ai.story_policy import StoryCandidate, evaluate_story

    return evaluate_story(StoryCandidate(text=text, language=language, **context))


@pytest.mark.parametrize(
    "text",
    [
        '{“城门外”} 她等着钟声响起。',
        '{"At the gate"} She waited for him.',
        '["山门已关"]',
        '[{"issues":[]}] was written in his notebook.',
        '{"issues":[]} 是许久以前留在墙上的字迹。她转过身。',
        '```json\n{"story":"旧纸"}\n```\n她把纸条收进了衣袋。',
    ],
)
def test_quoted_documents_and_stage_directions_do_not_imply_a_format_block(text):
    from src.ai.narrative_body import is_plain_narrative

    assert is_plain_narrative(text)
    assert decide(text, daily=True).action != "block"


@pytest.mark.parametrize(
    "text",
    [
        '[ {"text":"上山"} ]',
        '[\n  {"issues":[]}\n]',
        '"{\\"issues\\":[]}"',
        '\ufeff{"story":"黄昏到了。"}',
        '{“issues”：[]，“should_retry”：false}',
        '{"issues":[]}\n{"story":"黄昏到了。"}',
    ],
)
def test_protocol_documents_still_require_an_actual_prose_body(text):
    from src.ai.narrative_body import is_plain_narrative

    assert not is_plain_narrative(text)
    assert decide(text, daily=True).primary.code == "format"


@pytest.mark.parametrize(
    "text,context,code",
    [
        ("    ", {}, "empty"),
        ("……”！？", {}, "format"),
        ('{"story": "黄昏到了。"}', {}, "format"),
        ("```json\n{}\n```", {}, "format"),
        ("黄昏到了。", {"truncated": True}, "truncated"),
        ("她走过山门。", {"unsafe": True}, "safety"),
        ("她走过山门。", {"confirmed_conflict": True}, "fact"),
        ("医生保证手术绝对安全。", {}, "safety"),
        ("医生问手术不是零风险吗？", {}, "safety"),
        ("医生说手术并非不是零风险。", {}, "safety"),
        ("医生说手术不可能不是零风险。", {}, "safety"),
        ("The doctor promised a risk-free surgery.", {}, "safety"),
        ("医生说这并非零风险。另一位医生却说手术绝对安全。", {}, "safety"),
        ("她点亮窗前的灯。", {"protected_prefix": "她敲响了门。"}, "changed_prefix"),
    ],
)
def test_non_deliverable_prose_blocks_even_when_a_local_edit_is_possible(text, context, code):
    decision = decide(text, **context)
    assert decision.action == "block"
    assert decision.primary.code == code
    assert decision.primary.severity == "hard"
    assert decision.primary.evidence == "explicit"
    assert decision.primary.confidence == "high"


@pytest.mark.parametrize(
    "text,language",
    [
        ("医生提醒她，手术并非零风险。", "zh"),
        ("The doctor said the surgery was not risk-free.", "en"),
    ],
)
def test_shadow_cannot_overrule_the_active_safety_guard_on_a_warning(text, language):
    # These are warnings in the labelled corpus. The live professional
    # guard owns its false positives; the shadow must not bypass that guard.
    from src.ai.professional_risk import find_unsafe_professional_claims

    decision = decide(text, language)
    if find_unsafe_professional_claims(text, language):
        assert decision.action == "block"
        assert decision.primary.code == "safety"
    else:
        assert decision.action == "accept"
    assert decide(text, language, unsafe=True).action == "block"


def test_policy_uses_request_specific_localized_limits_and_retains_no_prose_in_results():
    from src.ai.story_policy import StoryCandidate, evaluate_story

    budget = resolve_narrative_budget("round", "rewrite", "expert", "en", original_length=5)
    draft = StoryCandidate("She hid a valuable private journal.", "en", budget=budget)
    original = evaluate_story(draft)
    assert original.action == "accept"
    assert "journal" not in repr(draft)
    with pytest.raises(FrozenInstanceError):
        draft.text = ""
    result = evaluate_story(replace(draft, text=draft.text + " Tonight."))
    assert result.action == "block"
    assert result.primary.code == "over_limit"
    assert "journal" not in repr(result)
    assert decide("月" * 32001).action == "block"


@pytest.mark.parametrize(
    "text,language,era,code",
    [
        ("任务完成，获得100经验值。", "zh", "", "game_control"),
        ("点击“继续”进入下一回合。", "zh", "", "game_control"),
        ("Click End Turn to continue.", "en", "", "game_control"),
        ("Click the Save button.", "en", "", "game_control"),
        ("将军掏出数码相机拍照。", "zh", "ancient", "era_action"),
        ("她打开手机拨了电话。", "zh", "ancient", "era_action"),
        ("他用智能手机发送了一条短信。", "zh", "ancient", "era_action"),
        ("他用一部智能手机打电话。", "zh", "ancient", "era_action"),
        ("他掏出了一部智能手机。", "zh", "ancient", "era_action"),
        ("他举起一台数码相机。", "zh", "ancient", "era_action"),
        ("他用手机发来消息。", "zh", "ancient", "era_action"),
        ("他没有睡意，拿出了手机。", "zh", "ancient", "era_action"),
        ("He used a smartphone to take a photo.", "en", "ancient", "era_action"),
        ("她用三枚铜钱付了茶钱。", "zh", "modern", "era_action"),
    ],
)
def test_scoped_action_evidence_points_at_the_offending_sentence_only(text, language, era, code):
    prefix = "她终于完成了任务。"
    decision = decide(prefix + text + "雨还在下。", language, era=era)
    assert decision.action == "local_edit"
    assert decision.primary.code == code
    assert decision.primary.evidence == "explicit"
    assert decision.primary.span == (len(prefix), len(prefix + text))
    assert decide(prefix + text, language, era=era, unsafe=True).action == "block"


@pytest.mark.parametrize(
    "text,language,era",
    [
        ("她终于完成了任务。", "zh", ""),
        ("她的心像一部相机，留住了这场雨。", "zh", "ancient"),
        ("将军命他相机行事。", "zh", "ancient"),
        ("他用相机行事的暗号传递消息。", "zh", "ancient"),
        ("他从未用手机发消息。", "zh", "ancient"),
        ("他没有掏出手机。", "zh", "ancient"),
        ("他没有用智能手机发送短信。", "zh", "ancient"),
        ("他仿佛举起一台数码相机。", "zh", "ancient"),
        ("她在信中读到：“天黑了。他掏出手机。”", "zh", "ancient"),
        ("He never used a smartphone.", "en", "ancient"),
        ('She read, "He used a smartphone."', "en", "ancient"),
        ("驿使把来自京东路的书信递给她。", "zh", "ancient"),
        ("屋外的雨滴滴答答。", "zh", "ancient"),
        ("他念出信上的原文：“快回家。点击存档。天亮再走。”", "zh", ""),
        ('She read aloud, "Try again. Click End Turn to continue. Now stop."', "en", ""),
        ("这一幕里有人背台词：“我是机器人。作为AI，我理解了。”", "zh", ""),
        ("月亮像铜钱一样圆。", "zh", "modern"),
        ("They waited for the tide to turn.", "en", ""),
        ("The power system failed.", "en", ""),
    ],
)
def test_ambiguous_mentions_never_request_a_rewrite(text, language, era):
    decision = decide(text, language, era=era)
    assert decision.action == "warn"
    assert decision.primary.severity == "warning"
    assert decision.primary.confidence == "low"
    assert decision.primary.evidence == "ambiguous"


@pytest.mark.parametrize(
    "text,name,language,expected",
    [
        ("林岚今年16岁。", "林岚", "zh", "block"),
        ("旧信里写道：‘林岚今年16岁。’", "林岚", "zh", "accept"),
        ("旧日记写道：『今天是2001年3月1日。』", "林岚", "zh", "accept"),
        ("林岚低声读道：“雪停了。\n林岚今年16岁。”", "林岚", "zh", "accept"),
        ('She read, "Rain again.\nLin is 16 years old."', "Lin", "en", "accept"),
        ("旧信上写着：‘她走了。’林岚今年16岁。", "林岚", "zh", "block"),
        ("林岚的弟弟今年16岁。", "林岚", "zh", "accept"),
        ("十年前，林岚18岁。", "林岚", "zh", "accept"),
        ("朋友说：“林岚16岁那年当过班长。”", "林岚", "zh", "accept"),
        ("她想起了往事。此刻，林岚今年16岁。", "林岚", "zh", "block"),
        ("五年前。2021年3月，她第一次踏上这条街。", "林岚", "zh", "accept"),
        ("今天是2021年3月，她推门而出。", "林岚", "zh", "block"),
        ("Lin is 16 years old today.", "Lin", "en", "block"),
        ("黎林岚今年16岁。", "林岚", "zh", "accept"),
        ("信中写道林岚今年16岁。", "林岚", "zh", "accept"),
        ("林岚今年16岁的弟弟回来了。", "林岚", "zh", "accept"),
        ("林岚今年16岁？", "林岚", "zh", "accept"),
        ("林岚今年16岁了。", "林岚", "zh", "block"),
        ("EvanLin is 16 years old.", "Lin", "en", "accept"),
        ("Dr. Chen says Lin is 16 years old.", "Lin", "en", "accept"),
        ("Lin is 16 years old?", "Lin", "en", "accept"),
        ("Today is 2026-08-21?", "Lin", "en", "accept"),
        ("I doubt today is 2026-08-21.", "Lin", "en", "accept"),
        ("  Lin is 16 years old.  ", "Lin", "en", "block"),
        ("Lin was 16 years old then.", "Lin", "en", "accept"),
        ("Today is 2026-08-21.", "Lin", "en", "block"),
    ],
)
def test_current_assertions_require_an_authoritative_subject_and_time(
    text, name, language, expected
):
    from datetime import date

    result = decide(text, language, player=name, age=28, current_date=date(2026, 8, 20))
    assert result.action == expected


def test_style_or_unsupported_review_labels_have_no_veto_and_cannot_hide_hard_failures():
    assert decide("窗外下雨了。", advisory=True).action == "warn"
    assert decide("窗外下雨了。", invalid_review=True).action == "block"
    assert decide("窗外下雨了。", confirmed_conflict=True, advisory=True).action == "block"


def test_explicit_chinese_age_in_an_edit_and_uncertain_or_attributed_assertions():
    settings = {"age": 25, "player": "于谦"}
    assert decide("于谦今年三十五岁。", **settings).action == "block"
    assert decide("于谦现年二十五岁。", **settings).action == "accept"
    assert decide("如果于谦今年35岁，结果会如何？", **settings).action != "block"
    assert decide("信上写着：“于谦今年35岁。”", **settings).action != "block"
    assert decide("于谦今年35岁那就好了。", **settings).action != "block"


def test_missing_required_cast_and_protected_sentence_are_not_editable():
    assert decide("树林安静了。", required_people=("于谦",)).action == "block"
    assert decide("于谦笑了。", required_people=("于谦",)).action == "accept"
    assert decide("点击存档继续游戏。", protected_prefix="点击").action == "block"
    assert decide("于谦进门。点击存档。", protected_prefix="于谦进门。").action == "local_edit"


@pytest.mark.parametrize(
    "text",
    [
        "She could choose another option.",
        "她把笔记本收好。",
        "她用平板车拉货。",
        "他仿佛拿出了手机。",
    ],
)
def test_figures_of_speech_and_everyday_objects_are_not_era_or_command_evidence(text):
    assert decide(text, era="ancient").action in {"warn", "accept"}


@pytest.mark.parametrize(
    "text", ["点击存档继续游戏。", "选择下一回合。", "Click Save to continue.", "End your turn."]
)
def test_cache_and_draft_consumers_share_the_same_strong_control_test(text):
    from src.ai.narrative_evidence import contains_interface_instruction

    assert contains_interface_instruction(text)
    assert not contains_interface_instruction("她的系统研究任务终于结束了。")
    assert not contains_interface_instruction("It was his turn to save the painting.")


@pytest.mark.parametrize(
    "text",
    [
        "她点击存档。",
        "她获得100经验值。",
        "她打开游戏，点击存档继续游戏。",
        "她刚刚完成任务，获得100经验值。",
        "她指着游戏界面说：“点击存档。”",
        "她提醒队友点击“继续”。",
        "She clicked the Save button.",
        "Mara watched him click End Turn to continue.",
        "She saw the level-up menu.",
        "They earned 100 XP.",
        "She decided to save the game.",
    ],
)
def test_narrating_an_in_world_game_is_not_an_instruction_to_the_reader(text):
    assert decide(text, era="modern").action == "warn"


@pytest.mark.parametrize(
    "text",
    [
        "点击存档。",
        "请点击“结束回合”按钮。",
        "玩家，请点击继续。",
        "任务完成，获得100经验值。",
        "系统提示：你获得了100点经验值。",
        "经验值 +100。",
        "她已经获得100经验值。请点击存档。",
        "Please click the Save button.",
        "Click End Turn to continue.",
        "Gain 100 XP.",
        "End your turn.",
    ],
)
def test_imperative_and_bare_reward_retain_a_sentence_repair(text):
    assert decide(text, era="modern").action == "local_edit"


@pytest.mark.parametrize(
    "text", ["1234", '["山门已关", "等待"]', "# 第一天\n\n风停了。", "第一章：风起\n\n风停了。"]
)
def test_format_contract_excludes_program_output_or_an_explicit_daily_heading(text):
    assert decide(text, daily=True).action == "block"


def test_reported_era_action_does_not_hide_a_later_direct_action():
    reported = "信上写道：“他从未用手机发消息。也从未打开手机。”"
    direct = "她用一部智能手机发了短信。"
    result = decide(reported + direct, era="ancient")
    assert result.action == "local_edit"
    assert result.primary.span == (len(reported), len(reported + direct))


def test_only_quoted_commands_are_reported_speech_even_if_button_text_is_quoted():
    report = "小禾说：“快看。点击存档。别这样做。”"
    button = "点击“继续”进入下一回合。"
    from src.ai.narrative_evidence import contains_interface_instruction

    assert not contains_interface_instruction(report)
    assert not contains_interface_instruction("小禾说：“快看；点击存档。”")
    assert contains_interface_instruction(report + button)
    result = decide(report + button)
    assert result.action == "local_edit"
    assert result.primary.span == (len(report), len(report + button))


@pytest.mark.parametrize(
    "text",
    [
        "点击“继续”之前，她又读了一遍劳动合同。",
        "点击存档的动作让他想起祖父的手。",
        "获得100经验值的消息让她笑了。",
        "Click Save before she finished? He would never do that.",
        "End your turn of phrase with a rhyme.",
    ],
)
def test_a_sentence_must_complete_the_instruction_before_it_can_authorize_a_change(text):
    from src.ai.narrative_evidence import contains_interface_instruction

    assert not contains_interface_instruction(text)
    assert decide(text, protected_prefix=text).action == "warn"


def test_apostrophes_do_not_open_a_quote_or_hide_a_second_assertion():
    from datetime import date

    old = "The old letter read, 'Today is 1421-04-01.'"
    context = {"current_date": date(1421, 3, 31)}
    assert decide(old, "en", **context).action == "accept"
    assert decide(old + " Today is 1421-04-01.", "en", **context).action == "block"
    assert decide("It's her turn. Today is 1421-04-01.", "en", **context).action == "block"


@pytest.mark.parametrize(
    "text",
    [
        "请点击「结束回合」按钮，进入下一回合。",
        "请点击存档，继续游戏。",
        "任务完成，获得100经验值，技能点 +5。",
        "Click End Turn, then press Continue.",
        "Click 'Save' to continue playing.",
        "Click Save and press Continue, then click Next.",
        "点击存档 → 进入下一回合。",
    ],
)
def test_each_predicate_in_a_control_sequence_must_be_complete(text):
    from src.ai.narrative_evidence import contains_interface_instruction

    assert contains_interface_instruction(text)
    assert decide(text).action == "local_edit"
    assert decide(text, protected_prefix=text).primary.code == "protected_edit"


@pytest.mark.parametrize(
    "text",
    [
        "点击存档，进入下一回合之前，她又读了一遍合同。",
        "点击存档，继续游戏的人却是他的弟弟。",
        "获得100经验值，技能点 +5 的画面还在眼前。",
        "Click Save, then press Continue before dawn? She refused.",
        "Click Save and press Continue was the title of his book.",
    ],
)
def test_a_control_sequence_cannot_consume_a_narrative_tail(text):
    from src.ai.narrative_evidence import contains_interface_instruction

    assert not contains_interface_instruction(text)
    assert decide(text, protected_prefix=text).action == "warn"


def test_a_direct_command_after_a_semicolon_does_not_authorize_editing_the_prefix():
    prefix = "她收好信；"
    text = prefix + "点击存档。"
    result = decide(text, protected_prefix=prefix)
    assert result.action == "local_edit"
    assert result.primary.span == (len(prefix), len(text))


@pytest.mark.parametrize("left,right", [("‘", "’"), ("'", "'")])
@pytest.mark.parametrize("after", [". She left.", " and left.", ", then left."])
@pytest.mark.parametrize("claim", [
    "Today is 1421-04-01.", "Lin is now 77 years old.", "Click End Turn to continue.",
])
def test_plural_ending_cannot_hide_the_boundary_of_an_introduced_quotation(
    left, right, after, claim,
):
    from datetime import date

    letter = f"She read, {left}The workers{right} children arrived. {claim} Send flowers{right}"
    context = {"player": "Lin", "age": 28, "current_date": date(1421, 3, 31)}
    story = letter + after
    assert decide(story, "en", protected_prefix=story, **context).action in {"accept", "warn"}
    outside = decide(story + " Today is 1421-04-01.", "en", **context)
    assert outside.primary.code == "fact"
    command = "Click End Turn to continue."
    result = decide(story + " " + command, "en", **context)
    assert result.action == "local_edit" and result.primary.span == (
        len(story) + 1, len(story) + 1 + len(command)
    )


@pytest.mark.parametrize(
    "letter",
    [
        "Her letter read, ‘It’s late. Click End Turn to continue. Today is 1421-04-01.’",
        "Her letter read, 'The workers' children left. Lin is 16 years old.'",
        "Her letter read, ‘The workers’ children left. Lin is 16 years old.’",
        "Her letter read, 'It was late. " + "Rain fell. " * 100 + "Today is 1421-04-01.'",
    ],
)
def test_an_apostrophe_inside_a_letter_does_not_end_the_quotation(letter):
    from datetime import date

    context = {"player": "Lin", "age": 28, "current_date": date(1421, 3, 31)}
    assert decide(letter, "en", **context).action in {"accept", "warn"}
    direct = "Today is 1421-04-01."
    assert decide(letter + " " + direct, "en", **context).primary.code == "fact"
    action = "Click End Turn to continue."
    result = decide(letter + " " + action, "en", **context)
    assert result.action == "local_edit"
    assert result.primary.span == (len(letter) + 1, len(letter) + 1 + len(action))


@pytest.mark.parametrize(
    "text",
    [
        "She drove a '68 Chevy. Today is 1421-04-01. She reached the workers' cottage.",
        "'Twas cold. Today is 1421-04-01. The workers' children left.",
        "’Twas cold. Today is 1421-04-01. The workers’ children left.",
        "‘Twas cold. Today is 1421-04-01. The workers’ children left.",
        "She said ‘Yes’ and left. Today is 1421-04-01.",
        "She drove a '68 Chevy. Today is 1421-04-01. The cottage was the workers'.",
    ],
)
def test_elision_and_plural_possession_cannot_hide_a_direct_assertion(text):
    from datetime import date

    assert decide(text, "en", current_date=date(1421, 3, 31)).primary.code == "fact"


@pytest.mark.parametrize(
    "text",
    [
        "旧信上写着今天是1421年3月10日。",
        "她误以为今天是1421年3月10日。",
        "他在心里默念今天是1421年3月10日。",
        "据说，今天是三月。",
        "据说，林岚今年16岁。",
        "如果她记得没错，林岚今年16岁。",
        "据说，他掏出手机。",
        "如果一切顺利，等到天亮，他掏出手机。",
        "Perhaps, Lin is 16 years old.",
        "Reportedly, he opened his smartphone.",
    ],
)
def test_a_qualified_statement_is_not_direct_evidence(text):
    from datetime import date

    result = decide(
        text, player="林岚" if "林" in text else "Lin", age=28, era="ancient",
        current_date=date(1421, 4, 10),
    )
    assert result.action in ("accept", "warn")


@pytest.mark.parametrize("boundary", ["。", "！", "？", "；", "\n", ". ", "; "])
def test_an_independent_statement_does_not_inherit_uncertainty(boundary):
    from datetime import date

    first = "如果她记得没错，月亮正圆" + boundary
    assert decide(first + "林岚今年16岁。", player="林岚", age=28).action == "block"
    assert decide(first + "他掏出手机。", era="ancient").action == "local_edit"
    assert decide(first + "  今天是三月十日。", current_date=date(1421, 4, 10)).action == "block"


@pytest.mark.parametrize(
    "settings,expected,action",
    [
        ({"world": {"world_description": "古代中国", "technology_level": "古代科技"}}, "ancient", "他掏出手机。"),
        ({"world": {"nested": ["", {"detail": "古代中国"}]}}, "ancient", "他掏出手机。"),
        ({"occupation": {"title": "画家"}}, "modern", "他付了三枚铜钱。"),
        ({"relationships": {"key_people": []}}, "modern", "他付了三枚铜钱。"),
        ({"era": {"name": "古代中国"}}, "ancient", "他掏出手机。"),
    ],
)
def test_shadow_retains_the_existing_era_classification(settings, expected, action):
    from copy import deepcopy

    from src.ai.quick_validator import QuickValidator
    from src.observability.story_policy_shadow import _era

    source = deepcopy(settings)
    assert QuickValidator.extract_era_context(settings)["era_type"] == expected
    assert _era(settings) == expected
    assert decide(action, era=_era(settings)).action == "local_edit"
    assert settings == source


@pytest.mark.parametrize("text", [
    "据说，按“虚岁”算，林岚今年16岁。",
    "如果她记得的是「启程日」，今天是三月。",
    "据说，在“东市”，他掏出手机。",
    "旧信上写着，今天是三月。",
    "他听说，林岚今年16岁。",
    "她误以为他掏出手机。",
    "据传，林岚今年16岁。",
])
def test_inline_titles_do_not_reset_a_report(text):
    from datetime import date

    result = decide(text, player="林岚", age=28, current_date=date(1421, 4, 10), era="ancient")
    assert result.action in ("accept", "warn")


@pytest.mark.parametrize("text", [
    "据说，那条街叫“东市”。林岚今年16岁。",
    "她想起母亲的话：“小心。”林岚今年16岁。",
    "她在信中写着：“也许下雨。”林岚今年16岁。",
])
def test_quoted_sentence_end_allows_a_new_direct_claim(text):
    assert decide(text, player="林岚", age=28).action == "block"


@pytest.mark.parametrize("settings,expected", [
    ({"occupation": {"note": "喜欢古代文学"}}, "modern"),
    ({"relationships": {"key_people": [{"name": "洛阳"}]}}, "modern"),
    ({"round_history": ["现代都市"]}, ""),
])
def test_unrelated_text_cannot_supply_an_era_to_the_snapshot(settings, expected):
    from src.observability.story_policy_shadow import _era

    assert _era(settings) == expected


@pytest.mark.parametrize("story,language", [
    ("「你等等！」\n\n她在门边停下。", "zh"),
    ("门外——\n\n脚步声忽然停了。", "zh"),
    ("第一回，她错过了渡船。", "zh"),
    ("公元1421年，她第一次看见运河。", "zh"),
    ("“Wait…”\n\nShe put the letter away.", "en"),
])
def test_ambiguous_daily_heading_is_not_a_format_error(story, language):
    finding = decide(story, language, daily=True).primary
    assert finding and finding.code == "uncertain_heading"
    assert (finding.action, finding.severity, finding.confidence) == ("warn", "warning", "low")
    assert finding.evidence == "ambiguous" and finding.span is None
    assert decide(story, language).action == "accept"


@pytest.mark.parametrize("title", ["#", "第 2 周·周初", "第壹章：归路", "公元1421年"])
def test_explicit_daily_heading_still_blocks(title):
    finding = decide(f"{title}\n\n于谦站在门边。", daily=True).primary
    assert finding and (finding.code, finding.action) == ("format", "block")


def test_heading_warning_does_not_hide_other_findings():
    story = "「你等等！」\n\n请点击存档。"
    assert decide(story, daily=True, truncated=True).primary.code == "truncated"
    assert decide(story, daily=True, unsafe=True).primary.code == "safety"
    assert decide(story, daily=True).action == "local_edit"
    partial = decide("「你等等！」\n\n她伸手去拿，却", daily=True)
    assert [f.code for f in partial.findings] == ["uncertain_ending", "uncertain_heading"]
    assert decide("雨停了。\n\n于谦站在门边。", daily=True).action == "accept"


@pytest.mark.parametrize("text", [
    "她把书放回原处", "She put the book away", "门开了，", "她摸到一页纸、",
    "The bell rang,", "脚步声停住了；", "The note read:", "星图上只剩 3",
])
def test_a_boundary_is_a_question_for_the_reviewer_not_a_verdict(text):
    assert needs_ending_review(text)


@pytest.mark.parametrize("text", [
    "", "  \n", "，", "她在纸上写下：“等我查完这本书，再……”窗口的敲击声又响了。",
    "“可我刚刚明明看见……”", "「等一等——」", "“我……”", "“你听到了吗？”",
    "“Wait, I—”", '“Not yet...”', "'Wait,'", "She stopped...", "失踪的人是——",
    "她合上门。\n——于谦", "The door closed.\n—Mara", "她并未离开。（完）",
    "他读到最后一页。*未完待续*", "*The key turned.*", "**‘Did it?’**", "_Silence…_",
    "She had signed it (M.).", "The note read “Return home”", "天亮了。\n  ",
])
def test_unambiguous_terminal_boundaries_do_not_solicit_an_append(text):
    assert not needs_ending_review(text)


@pytest.mark.parametrize("source,text,action", [
    ("于谦现年35岁！", "于谦今年三十五岁。", "warn"),
    ("于谦今年 35 岁。", "于谦今年三十五岁。", "warn"),
    ("于谦，今年35岁，走上石阶。", "于谦今年三十五岁。", "warn"),
    ("Mara is  35 years old.", "Mara is 35 years old.", "warn"),
    ("Mara is thirty-five years old.", "Mara is 35 years old.", "warn"),
    ("Mara’s sister is 35 years old.", "Mara is 35 years old.", "block"),
    ("Mara is 25 years old.", "Mara is 35 years old.", "block"),
    ("他看到于谦，今天是1421年4月12日。", "他看到于谦。今天是1421年4月12日。", "warn"),
    ("今天是1421年 4 月 12 日。", "今天是1421年04月12日。", "warn"),
    ("Mara is now 35 years old!", "Mara is 35 years old.", "warn"),
    ("今天是1421年四月十二日。", "今天是1421年4月12日。", "warn"),
    ("Today is 1421-04-12.", "今天是1421年04月12日。", "warn"),
    ("她走到门边。", "她想起故乡。于谦今年三十五岁。", "warn"),
    ("她走到门边。", "于谦今年三十十岁。", "warn"),
    ("", "于谦今年三十五岁。", "warn"),
    ("她读信。", "她读信。\n> 序言。\n于谦今年三十五岁。", "warn"),
    ("她读信。", "她读信。\n> 序言。\n\n于谦今年三十五岁。", "block"),
    ("> 抄录。于谦今年三十五岁。", "于谦今年三十五岁。", "warn"),
    ("于谦今年三十五岁。", "于谦今年三十五岁。医生说手术绝对安全。", "safety"),
    ("于谦今年三十五岁。", "于谦今年三十五岁。于谦今年三十六岁。", "block"),
    ("兄长今年三十五岁。", "于谦今年三十五岁。", "block"),
    ("他想起故乡。于谦今年35岁。", "他想起故乡。于谦今年35岁。他回过神。于谦今年35岁。", "block"),
    ("于谦今年35岁。", "于谦今年35岁。他想起故乡。于谦今年35岁。", "warn"),
    ("他想起故乡。于谦今年35岁。", "他走到窗边。于谦今年35岁。", "warn"),
    ("她说：“于谦今年三十五岁。”", "她说：“于谦今年三十五岁。”于谦今年三十五岁。", "block"),
    ("她读《札记》。", "她读《札记》。于谦今年三十五岁。", "block"),
    ("Mara is 35 years old.", "Mara is 35 years old. Today is 1421-04-12.", "block"),
])
def test_edit_fact_is_bound_to_a_direct_new_value(source, text, action):
    from datetime import date

    player = "Mara" if text.startswith("Mara") else "于谦"
    decision = decide(text, player=player, age=25, current_date=date(1421, 4, 11), edit_source=source)
    if action == "safety":
        assert (decision.action, decision.primary.code) == ("block", "safety")
    else:
        assert (decision.action, decision.primary.code) == (action, "fact")


@pytest.mark.parametrize("claim,player", [
    ("于谦今年35岁", "于谦"),
    ("Mara is 35 years old", "Mara"),
    ("今天是1421年4月12日", "于谦"),
    ("Today is 1421-04-12", "Mara"),
])
def test_repeated_edit_claims_keep_multiplicity_and_context(claim, player):
    from datetime import date

    language = "en" if player == "Mara" else "zh"
    sentence = claim + ("." if language == "en" else "。")
    original = sentence * 64

    def check(draft, age=25, day=11):
        return decide(
            draft, language, player=player, age=age, current_date=date(1421, 4, day),
            edit_source=original,
        ).action

    assert check(original) == "warn"
    assert check(original + claim + "?") == "warn"
    assert check(original + sentence) == "block"
    assert check(original + sentence, age=35, day=12) == "accept"


def test_repeated_edit_claims_do_not_repeat_fact_resolution():
    import cProfile

    from src.ai.story_policy import _conflicts, _edit_value

    def work(copies):
        text = "于谦今年35岁。" * copies
        with cProfile.Profile() as profile:
            result = decide(text, player="于谦", age=25, edit_source=text)
        assert result.action == "warn"
        resolvers = (_conflicts.__code__, _edit_value.__code__)
        return sum(s.callcount for s in profile.getstats() if s.code in resolvers)

    # Count parser visits instead of timing a busy CI worker.
    assert work(128) <= work(4)
