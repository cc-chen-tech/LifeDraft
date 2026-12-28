"""The shadow policy shares interval evidence without inheriting every ledger rule."""

from datetime import date

import pytest

from src.ai.story_policy import StoryCandidate, evaluate_story
from src.game.continuity_ledger import ContinuityLedger

pytestmark = pytest.mark.unit
TODAY = date(1421, 4, 10)


def decisions(text, language="zh"):
    ledger = ContinuityLedger().validate_story(
        text, date_info={"year": TODAY.year, "month": TODAY.month}, week=0, round_number=0,
    )
    decision = evaluate_story(StoryCandidate(text, language, current_date=TODAY))
    return [issue.code for issue in ledger.issues], decision.primary.code if decision.primary else None


@pytest.mark.parametrize("text", [
    "今天是1420年3月15日至1420年4月10日那场战事结束一周年。",
    "今天是1421年4月11日到五月初的轮值安排公布日。",
    "他看过旧信。“明日再来。”如今是1421年3月初至四月底的账册归档日。",
    "今天是1421年3月15日\n至4月10日那场战事结束一周年。",
    "今天是1421年3月——四月的账册归档日。",
    "今天是421年3月到4月的卷宗整理日。",
])
def test_month_intervals_cannot_become_conflicting_facts(text):
    assert decisions(text) == ([], None)


@pytest.mark.parametrize("text", [
    "今天是1421年3月——四月才会动身。",
    "今天是1421年3月15日至4月10日的结算日。今天是1421年3月15日。",
    "今天是1421年3月15日。今天是1421年3月15日至4月10日的结算日。",
    "今天是1420年4月，城门依旧紧闭。",
])
def test_intervals_do_not_mask_an_independent_current_date(text):
    assert decisions(text) == (["date_mismatch"], "fact")


@pytest.mark.parametrize("text,language,ledger,policy", [
    ("今天是1421年4月11日。", "zh", [], "fact"),
    ("今天是1421年4月11日——五月才会动身。", "zh", [], "fact"),
    ("今天是421年4月10日。", "zh", [], "fact"),
    ("Today is 1421-04-11.", "en", [], "fact"),
    ("Today is 1421-04-10.", "en", [], None),
    ("今天是三月。", "zh", ["date_mismatch"], "fact"),
    ("1421年3月15日清晨，他推开门。", "zh", ["date_mismatch"], None),
    ("他抬头说：“今天是1421年3月。”", "zh", ["date_mismatch"], None),
    ("如果今天是1421年3月，我们就动身。", "zh", [], None),
])
def test_each_gate_keeps_its_own_supported_assertions(text, language, ledger, policy):
    assert decisions(text, language) == (ledger, policy)


@pytest.mark.parametrize("text,conflict", [
    ("今天是1421年3月签署的合约到期之日。", False),
    ("今天是1421年4月10日签署的合约到期之日。", False),
    ("今天是三月十日。", True),
    ('今天是三月"济民会"颁发的票据兑付的日子。', False),
    ("今天是1420年3月15日08:30:12“济民会”开始执行的合约到期之日。", False),
    ("今天是三月，还是“今天是五月”？", False),
    ('今天是三月，还是"今天是五月"？', False),
    ('今天是三月，还是"今天是五月"？现在是六月。', True),
    ('他答："今天是三月"，他又说："今天是五月"。', False),
    ('旧信上写着一行字，内容如下："今天是三月"。', False),
    ('旧信上写着一行字，内容如下："今天是三月"。现在是五月。', True),
    ('他读到“假如城门已开”四个字。今天是三月。', True),
    ('今天是三月，“谁先上城？”他问。', True),
    ('他说："今天是三月。', False),
    ("今日是1420年四月十一日。", True),
    ("今天，三月十日，城门紧闭。", True),
    ("今天是\n三月十日。", True),
    ("按农历，今天是1421年3月十日。", False),
    ("今天是1421年3月十日吗？", False),
    ("今天是1421年4月10日？", False),
    ("今天是1421年3月，还是1421年4月？", False),
    ("今天是1421年4月10日，还是1421年4月11日？", False),
    ("今天是三月到四月的账册归档日。", False),
    ("今天是1421年4月10日\n至五月的账册归档日。", False),
    ("今天是三月——四月才会开城。", True),
    ("今天是三月，城门怎么还不开？", True),
    ("今天是1421年3月签署的合约到期之日。如今已是五月。", True),
    ("今天是1421年4月11日早上八点。", False),
    ("今天是1421年4月10日早上八点。", True),
    ("据说今天是三月十日。", False),
    ("今天是421年4月10日签署的合约到期之日。", False),
    ("今天是三月十五日上午八点半。", True),
    ("今天是1420年4月15日 08:30:12。", True),
    ("今天是1421年4月10日8时30分12秒。", True),
    ("今天是三月08:30签署的合约到期之日。", False),
    ("今天是三月15日上午八时三十分十二秒那场会议的纪念日。", False),
    ("今天是1421年4月10日08:30:12至五月初的轮值安排公布日。", False),
    ("今天是三月，还是今天是五月？", False),
    ("今天是1421年4月10日，还是四月十一日早上8点30分？", False),
    ("今天是三月，还是今天是五月？如今已是六月。", True),
    ("今天是三月十五日：4月才会开城。", True),
    ("今天是三月十五日08:30:12：4月才会开城。", True),
    ("今天是三月十五日08:30:12签署的合约到期之日。", False),
    ("今天是1421年4月　10日 星期一 上午八点半。", True),
    ("今天是1421年4月　11日 星期一 上午八点半。", False),
    ("今天是1421年4月\t10日 星期一 08：30：12：12、清点入库。", True),
    ("今天是1421年4月 10日 08:30:12签署的合约到期之日。", False),
    ("今天是1421年4月 08:30:12。", False),
    ("今天是三月，还是1421年4月 11日 星期一 08:30:12？", False),
    ('旧信上写着几个字，原文是："今天是三月"。', False),
    ('旧信上写着几个字，原文是："今天是三月"。现在是五月。', True),
])
def test_shadow_uses_complete_assertions_and_preserves_advisories(text, conflict):
    result = evaluate_story(StoryCandidate(text, "zh", current_date=date(1421, 4, 11), advisory=True))
    assert result.primary is not None
    assert (result.action, result.primary.code) == (("block", "fact") if conflict else ("warn", "advisory"))
