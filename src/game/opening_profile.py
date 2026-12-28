"""Keep character bios separate from the events players actually experience."""

from __future__ import annotations

import re
from typing import Any

# A day-by-day outline inside a bio otherwise becomes an established fact in
# the next story prompt. Past events with their own time anchor remain valid.
_DAY_MARKER = re.compile(
    r"第[零〇一二三四五六七八九十百两\d]+(?:天(?!性)|日|晚)|(?:开局|回镇|返乡)头几天"
    r"|\b(?:day\s+\d+|(?:the\s+)?(?:first|second|third|fourth|fifth|\d+(?:st|nd|rd|th)) day)\b",
    re.I,
)
_PAST = re.compile(
    r"年前|去年|上月|上周|当年|小时候|童年|曾经|就读|读书时|过去|此前|早年"
    r"|(?:报到|入学|开学|上学|入职|上班|工作|相识|认识|见面)(?:的)?$"
    r"|\b(?:ago|last year|childhood|school|college|used to)\b|\b(?:from|since)\s+$",
    re.I,
)
_MATERNAL_COUSIN = re.compile(
    r"母亲(?P<mother>[\u4e00-\u9fff]{0,4})的(?:妹妹|姐姐|姐妹)[\u4e00-\u9fff]{0,4}的(?:女儿|儿子|孩子)"
)


def opening_profile_text(text: str) -> str:
    """Drop scripted scenes, retaining complete, independently grounded sentences."""
    if not _DAY_MARKER.search(text) and not _MATERNAL_COUSIN.search(text):
        return text
    parts = []
    for sentence in re.split(r"(?<=[。！？.!?\n])", text):
        if any(
            not _PAST.search(sentence[: mark.start()])
            and not re.match(
                r" (?:of (?:school|college|work)|(?:we|they) met)\b|就(?:认识|相识|结识)",
                sentence[mark.end() :],
                re.I,
            )
            for mark in _DAY_MARKER.finditer(sentence)
        ):
            # Later sentences can contain independent family or identity facts.
            continue
        parentage = _MATERNAL_COUSIN.search(sentence)
        if parentage:
            # The children of two sisters call the other's mother 姨妈. Avoid
            # changing unrelated aunts, or inferring lineage from 表姐 alone.
            sentence = re.sub(
                r"((?:催|劝|提醒|让)[他她](?:当面|亲自)?(?:向|跟|给|和))姑妈(?=说|讲|谈|解|道|交|坦|求|报|认|[。，])",
                r"\1姨妈",
                sentence,
            )
            mother = parentage["mother"]
            if mother:
                sentence = re.sub(
                    rf"((?:称呼?|叫|喊){re.escape(mother)}(?:为|做)?)姑妈",
                    r"\1姨妈",
                    sentence,
                )
        parts.append(sentence)
    return "".join(parts).strip()


def opening_person(person: dict[str, Any]) -> dict[str, Any]:
    """Normalize the two relationship aliases before either one is persisted."""
    result = dict(person)
    for key in ("relationship", "relationship_desc", "description"):
        value = result.get(key)
        if isinstance(value, str):
            result[key] = opening_profile_text(value) or result.get("role", "")
    return result
