"""An interval or a reference to a month cannot move the scene clock."""

import pytest

from src.game.continuity_ledger import ContinuityLedger

pytestmark = pytest.mark.unit


def observed(text):
    result = ContinuityLedger().validate_story(
        text, date_info={"year": 1421, "month": 4}, week=0, round_number=0
    )
    return [issue.observed for issue in result.issues if issue.code == "date_mismatch"]


@pytest.mark.parametrize("separator", ["，", ",", "；", ";", "。", " ", ""])
def test_release_smoke_register_does_not_date_the_scene(separator):
    # The failed smoke used an interval in a register, in dialogue.
    text = (
        f"于谦指着册子上的字迹，“你看{separator}三月到四月，出没的地点都集中在偏西一带，"
        "靠近黄河河套。可去年秋天，报的多是偏东、靠近蓟镇的地方。”"
    )
    assert observed(text) == []


@pytest.mark.parametrize(
    "span",
    [
        "三月到四月",
        "三月初至三月底",
        "三月十五日至四月初五",
        "3月1日—4月10日",
        "1420年3月 至 1420年4月",
        "3月-四月",
        "三月～4月",
        "四月——五月",
        "二月~三月",
    ],
)
def test_period_is_scoped_to_the_two_endpoints(span):
    assert observed(f"{span}，守军记下了每一处足迹。") == []
    assert observed(f"{span}，但今天是三月。") == ["三月"]
    assert observed(f"今天是三月，{span}的记录都在这里。") == ["三月"]


@pytest.mark.parametrize(
    "text",
    [
        "账簿摊开，三月的记录都在这里。",
        "帐外下着雨；五月的信还没送到。",
        "三月的账单压在砚台下。",
        "他问：“三月，谁在关口值守？”",
        "按农历，三月初五才出发。",
        "旧信上写着：‘今天是三月。’",
        "你看，三月到四月，今天是四月。",
        "四月十五日，校场又响起了鼓声。",
    ],
)
def test_month_references_do_not_imply_a_current_scene(text):
    assert observed(text) == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("今天是三月，到四月再议。", "三月"),
        ("今天是三月——四月才会开始征粮。", "三月"),
        ("今天是三月——四月一日我们就要出发。", "三月"),
        ("今天是三月——四月是下个月。", "三月"),
        ("今天是1420年4月15日 星期一。", "1420年4月"),
        ("今天是1420年4月的最后一天 星期一。", "1420年4月"),
        ("三月到四月的记录都在这里；今天是五月——六月才会开始征粮。", "五月"),
        ("按公历而非农历，今天是1420年4月15日。", "1420年4月"),
        ("这里说的是公历，不是农历，今天是三月。", "三月"),
        ("今天是1420年4月15日星期一。", "1420年4月"),
        ("今天是1420年4月的最后一天。", "1420年4月"),
        ("1420年4月第三天清晨，钟声响了。", "1420年4月"),
        ("今天是三月，到仓里核对账册。", "三月"),
        ("今天是三月初，至四月初他才能回京。", "三月初"),
        ("“今天是三月。”于谦答道。", "三月"),
        ("他说：‘今天是三月。’", "三月"),
        ("他指着三月到四月的册子，但现在已经是五月了。", "五月"),
        ("三月初，于谦推开窗。", "三月初"),
        ("雪停了。\n\n三月十五日，雨又落下来。", "三月"),
        ("1420年4月，校场又响起了鼓声。", "1420年4月"),
        ("今天是1421年三月十五。", "1421年三月"),
        ("今天是1421年5月15日。", "1421年5月"),
    ],
)
def test_explicit_current_claims_and_scene_datelines_are_still_checked(text, expected):
    assert observed(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "今天已经是三月以来第三次下雨了。",
        "今天是1420年三月那笔旧债的还款日。",
        "今天已经是三月十五日至二十日签订的契约到期的日子。",
        "难道现在已经是三月了？",
        "他问：‘今天已经是三月了吗？’她答：‘不，四月了。’",
        "旧信上写着：\n‘今天是三月。’",
        "按农历算，今天是三月初五。",
        "按阴历，今日是三月初五。",
        "换算成农历，今天是三月初五。",
        "按当地的农历，今天是三月初五。",
        "老人按农历算，今天是三月初五。",
        "今天是三月——四月会费的缴纳截止日。",
        "他问：“今天是三月最后一天，还是四月第一天？”",
        "他问：“今天是三月三十一日星期一，还是四月一日星期二？”",
        "今天是1420年3月15日至1420年4月10日那场战事结束一周年。",
        "今天是三月——四月的账册归档日。",
        "今天是三月最后一天那封旧信的落款日。",
        "三月 的账簿躺在柜中。",
        "你看，三月到\n五月，骑兵的踪迹一直集中在河套。",
        "三月\n至五月，粮船不曾进港。",
        "三月　至　五月，城内很安静。",
        "三月 – 五月，城内很安静。",
    ],
)
def test_nonassertions_do_not_force_a_new_draft(text):
    assert observed(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "1420年4月15日清晨，于谦走进大堂。",
        "1421年3月15日上午，于谦走进大堂。",
        "1420年4月初的一个清晨，于谦走进大堂。",
        "三月初五夜里，于谦走进大堂。",
        "三月中旬，于谦走进大堂。",
        "夜雨停了。1420年4月15日，于谦走进大堂。",
        "1420年4月15日——大雨封城。",
        "今天，三月初五，我们动身赴京。",
        "今日是三月十五。",
        "今天是\n三月十五日清晨。",
        "日记上的字迹已经模糊，他抬头对我说：‘今天是三月。’",
        "他收起写过的日记，抬头说，“今天是三月。”",
        "他把旧信收好，一字一句地说，“今天是三月。”",
        "他看完旧信上的字后抬头问道：“今天是三月。”",
        "于谦把日记写完，抬头答道：‘今天是三月。’",
        "旧信上写着：\n‘今天是三月。’如今已是五月。",
    ],
)
def test_complete_scene_dates_and_attributed_speech_are_checked(text):
    assert len(observed(text)) == 1


def test_document_attribution_does_not_widen_its_scope_across_speakers():
    ledger = ContinuityLedger({"immutable_identities": {"于谦": {"relationships": ["主角"]}}})
    text = "旧信上写着：‘于谦现在三十岁。’日记上的字迹已经模糊，他抬头说：‘于谦现在三十岁。’"
    direct = "他把旧信收好，一字一句地说，“于谦现在三十岁。”"
    assert [i.observed for i in ledger._validate_ages(direct, {"age": 23})] == ["30"]
    assert [i.observed for i in ledger._validate_ages(text, {"age": 23})] == ["30"]


@pytest.mark.parametrize(
    "text",
    [
        "卷宗上写得很清楚：“今天是三月。”",
        "日记里记下了这样一句话：“今天是三月。于谦现在三十岁。”",
        "封皮上有一行小字，是父亲的笔迹——“今天是三月。”",
        "于谦想核对去年\n三月，骑兵究竟在哪里。",
        "明年\n三月，官兵才会到达。",
        "他问：“今天是三月，还是四月？”我答：“四月。”",
        '他问："今天是三月"？',
        '他问："今天是三月"，还是"今天是五月"？',
        '他问：“今天是三月”，还是“今天是五月？”',
        '他问：今天是三月，还是今天是五月？',
        "他问：“今天是三月”？",
        '他问："今天是三月" ?',
    ],
)
def test_document_and_relative_dates_are_not_present_day_assertions(text):
    ledger = ContinuityLedger({"immutable_identities": {"于谦": {"relationships": ["主角"]}}})
    result = ledger.validate_story(
        text, date_info={"year": 1421, "month": 4, "age": 23}, week=0, round_number=0
    )
    assert result.passed


@pytest.mark.parametrize(
    "text",
    [
        '他说："今天是三月"，随即推开了门。',
        "今天是1420年4月15日上午八点半。",
        "今天是1420年4月15日 上午八点半。",
        "今天是1420年4月15日 星期一 上午八点半。",
        "今天是1420年4月15日08:30:12:12、清点入库。",
        "今天是1420年4月15日上午8点30分。",
        "今天是1420年4月15日上午八时三十分十二秒。",
        "今天是1420年4月15日 08:30:12。",
        "今天是三月十五日：4月才会开城。",
        "今天是三月十五日08:30:12：4月才会开城。",
        "今天是1420年4月15日08:30:12:1、清点入库。",
        "今天是1420年4月：1421年才会归还。",
        "今天是1420年4月15日（晴）。",
        "今天是1421年3月15日午时。",
        "今天是1421年3月15日早上八点。",
        "于谦想起了往事。今日是三月初五。",
        "老者说：“今天是三月十五日……”",
    ],
)
def test_explicit_dates_with_a_clock_time_or_aside_still_count(text):
    assert len(observed(text)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "于谦摊开旧信，上面写着：“今天是三月。于谦现在三十岁。”",
        "卷宗上最后一行，写着：“今天是三月。”",
        "旧信上写着，“今天是三月。”",
        "旧信上的字是：“今天是三月。”",
        "纸上的字清晰可辨：“今天是三月。”",
        "旧信上的字是：“于谦现在三十岁。”",
        "日记上写着，“于谦现在三十岁。”",
    ],
)
def test_written_predicate_can_follow_a_document_in_the_previous_clause(text):
    ledger = ContinuityLedger({"immutable_identities": {"于谦": {"relationships": ["主角"]}}})
    assert ledger.validate_story(
        text, date_info={"year": 1421, "month": 4, "age": 23}, week=0, round_number=0
    ).passed


@pytest.mark.parametrize(
    "text",
    [
        "1420年4月15日清晨，于谦推开门，问道：“粮草到了吗？”",
        "今天是三月，你为何还不动身？",
        '他说："今天是三月"，怎么还不动身？',
        "三月到四月，斥候从未见过他。今天是五月，粮草怎么还没到？",
    ],
)
def test_unrelated_question_does_not_cancel_a_conflicting_date(text):
    assert len(observed(text)) == 1


@pytest.mark.parametrize(
    ("lead", "current"),
    [
        ("他看完卷宗上记载的证词随即说", True),
        ("他看完这封旧信上的字低声回答", True),
        ("他看完旧信上写的地址后低声回答", True),
        ("他看完旧信上的字又说", True),
        ("他看完旧信上的字随即说", True),
        ("他把日记写完后接着说", True),
        ("他读完旧信上的字不紧不慢地说", True),
        ("他看完旧信上写着的那句话便说", True),
        ("他看完旧信上的字后回答", True),
        ("他看完日记里写着的字低声回答", True),
        ("他看完旧信上写着的那句话后开口说", True),
        ("他看完旧信上的字后说了一句", True),
        ("他看完旧信上的字后低声补充", True),
        ("我看清纸上的字便答了一声", True),
        ("他把日记写完后说", True),
        ("他在日记里写下日期后抬头说", True),
        ("他在日记里写下日期后，抬头说", True),
        ("他读完卷宗上记载的证词后问道", True),
        ("他看完旧信上写着的那句话后低声补充", True),
        ("我看清纸上写着的字便答了一声", True),
        ("他看清信上的字轻声说道", True),
        ("他看完信上的字问了一句", True),
        ("旧信上写着战后近况", False),
        ("日记里记着午后见闻", False),
        ("旧信上写着一行字，内容如下", False),
        ("日记里记着父亲当年的回答，原文如下", False),
        ("卷宗的封皮上写着几行字，全文如下", False),
        ("旧信上写着一行字，他却回答", True),
        ("旧信上写着一行字，他说，内容如下", True),
        ("卷宗记着战后问答", False),
        ("日记上写着午后的回答", False),
        ("他读完旧信上父亲当年的低声回答", False),
        ("旧信上写着父亲读完日记后的低声回答", False),
        ("他在卷宗上记下战后问答", False),
        ("他在日记里写下父亲最后的回答", False),
        ("他把日记写完后又写下父亲当年的低声回答", False),
        ("他看完日记里记着的那段传说", False),
        ("旧信上写着父亲当年的低声回答", False),
        ("日记里记着他当年的低声回答", False),
        ("旧信上写着父亲当年的回答", False),
        ("日记上记着他当时的回答", False),
        ("卷宗记下了当日的问答", False),
        ("信上写着他的解释", False),
        ("旧信上写的是父亲当年的解释", False),
        ("日记里记的是他当时的回答", False),
        ("卷宗上记的是当日的问答", False),
        ("旧信上写着他最后的回答", False),
        ("父亲当年的回答就写在旧信上", False),
        ("他把答复写在旧信上，随后起身说", True),
        ("他把答复写在旧信上后低声补充", True),
        ("旧信上的最后几个字仍然清晰", False),
        ("纸上最后一行字是", False),
    ],
)
@pytest.mark.parametrize(
    ("claim", "code"),
    [
        ("今天是三月。", "date_mismatch"),
        ("今天是1420年4月。", "date_mismatch"),
        ("于谦现在三十岁。", "age_mismatch"),
    ],
)
def test_written_content_and_later_speech_use_distinct_clocks(lead, current, claim, code):
    ledger = ContinuityLedger({"immutable_identities": {"于谦": {"relationships": ["主角"]}}})
    result = ledger.validate_story(
        f"{lead}：“{claim}”",
        date_info={"year": 1421, "month": 4, "age": 23}, week=0, round_number=0,
    )
    assert [issue.code for issue in result.issues] == ([code] if current else [])


def test_written_modifiers_do_not_override_the_final_speaker_of_a_year():
    assert observed("他看完旧信上写着的那句话便说：“今天是1420年4月。”") == ["1420年4月"]


@pytest.mark.parametrize("clock", ["八点半", "8点30分", "八时三十分十二秒", "08:30:12"])
def test_clock_in_a_modifier_or_alternative_is_not_a_date_claim(clock):
    assert observed(f"今天是三月十五日上午{clock}那场会议的纪念日。") == []
    assert observed(f"今天是三月{clock}那场会议的纪念日。") == []
    assert observed(f"今天是三月十五日上午{clock}，还是四月十五日上午{clock}？") == []


def test_ascii_quotes_delimit_written_dates_without_hiding_current_speech():
    assert observed('旧信上写着一行字，内容如下："今天是三月"。他说："今日是五月"。') == ["五月"]


@pytest.mark.parametrize("date", ["三月", "1420年3月15日08:30:12"])
def test_an_opening_ascii_quote_does_not_end_a_date_predicate(date):
    assert observed(f'今天是{date}"济民会"开始执行的合约到期之日。') == []
    assert observed(f'他答："今天是{date}"，抬起了头。') != []


@pytest.mark.parametrize("hour", ["08:30:12", "08：30：12", "上午八点半"])
@pytest.mark.parametrize("spacing", ["", " ", "　", "\t"])
def test_a_clock_is_read_in_full_before_looking_for_a_clause_boundary(hour, spacing):
    stamp = f"1420年4月15日{spacing}星期一{spacing}{hour}"
    for number in (1, 12, 123):
        assert observed(f"今天是{stamp}：{number}、清点入库。") == ["1420年4月"]
    assert observed(f"今天是{stamp}。") == ["1420年4月"]
    assert observed(f"今天是{stamp}的订单交割日。") == []
    assert observed(f"今天是三月十五日，还是{stamp}？") == []


@pytest.mark.parametrize("caption", ["原文是", "内容是", "全文为", "原文", "内容如下", "文字如下"])
def test_a_caption_has_no_independent_speaker_or_clock(caption):
    ledger = ContinuityLedger({"immutable_identities": {"于谦": {"relationships": ["主角"]}}})
    claim = "今天是三月。于谦现在三十岁。"
    for source in ("旧信上写着一行字", "日记里记着父亲当年的回答"):
        assert ledger.validate_story(
            f"{source}，{caption}：“{claim}”",
            date_info={"year": 1421, "month": 4, "age": 23}, week=0, round_number=0,
        ).passed
        assert observed(f"{source}，他却说，{caption}：“今天是三月。”") == ["三月"]
