"""Detect non-answers before they become source material for another summary."""

import re

from src.utils.financial_narrative import contains_authoritative_financial_state

_PLACEHOLDERS = {
    "none",
    "null",
    "n/a",
    "[object object]",
    "review unavailable",
    "这段经历暂时无法总结",
    "本周充实而忙碌",
    "this week was full and busy",
    "暂无总结内容",
    "本周平静地度过了",
    "this week passed quietly",
    "这4周平静地度过了",
    "these 4 weeks passed quietly",
    "这一年充满了各种经历",
    "this year was full of experiences",
    "完整记录仍保存在事件账本中",
    "the complete record remains preserved in the event ledger",
}
_DATE_PREFIX = re.compile(r"^\[(?:\d{4}-\d{2}-\d{2}|(?:days|天数)\s+\d+[–-]\d+)\]\s*", re.I)
_REFUSAL = re.compile(
    r"^(?:对不起|抱歉|很抱歉|作为(?:一个)?(?:ai|人工智能)|"
    r"请(?:先)?提供.{0,16}(?:材料|原文|故事|经历|内容)|"
    r"(?:(?:由于|因为)?(?:缺少|缺乏|没有|未收到|我没有收到|未提供|没有提供|未能获取)"
    r".{0,20}?(?:材料|资料|背景|信息|故事|经历|内容|原文)|"
    r"(?:故事|资料|材料|内容|信息|背景)(?:不足|不充分|缺失))"
    r".{0,16}?(?:无法|不能|难以|请.{0,5}(?:提供|补充))|"
    r"(?:我)?(?:无法|不能).{0,15}(?:总结|生成|请求|协助|回顾|概括)|"
    r"(?:there is (?:insufficient|no)|there (?:isn't|is not|isn’t) enough|"
    r"i (?:do not|don't|don’t) have (?:enough|any)) (?:information|context|material|evidence)\b|"
    r"(?:i(?:'m| am) sorry|i (?:cannot|can't|am unable to)|as an ai|please provide)\b)",
    re.I,
)


def usable_summary(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = _DATE_PREFIX.sub("", value.strip().strip("*_#> ~\t\r\n"))
    return (
        bool(re.search(r"[^\W\d_]", text))
        and not text.startswith(("{", "[", "```"))
        and text.rstrip("。.！!").lower() not in _PLACEHOLDERS
        and not _REFUSAL.search(text)
        and not contains_authoritative_financial_state(text)
    )
