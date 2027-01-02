"""Revise an oversized listening chapter without publishing a partial edit."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Optional

from src.ai.budgets import GenerationOperation, NarrativeBudget, measure_narrative_length
from src.ai.text_quality import normalize_generated_story


def _size(text: str) -> int:
    return measure_narrative_length(text, "zh")


def _complete(text: str) -> bool:
    if (
        not text.endswith(("。", "！", "？", "。”", "！”", "？”", "……", "……”"))
        or not text.isprintable() or text.strip() != text
        or any(char in text for char in "{}[]<>【】")
    ):
        return False
    # A cut may not open a quotation or finish one from the previous paragraph.
    stack = []
    closing = {"“": "”", "‘": "’", "「": "」", "『": "』", "（": "）"}
    for token in text:
        if token in closing:
            stack.append(closing[token])
        elif token in closing.values() and (not stack or stack.pop() != token):
            return False
    return not stack and not text.count('"') % 2


def _letters(text: str) -> str:
    return "".join(c for c in text if c.isalnum())


def _shortens(before: str, after: str) -> bool:
    # Discard only an optional edit. A shorter unrelated passage or a
    # quotation moved from a different paragraph is not a line edit.
    original, shortened = _letters(before), _letters(after)
    if len(set(shortened)) < 5 or len(shortened) * 5 < len(original):
        return False
    if sum((Counter(original) & Counter(shortened)).values()) * 10 < len(shortened) * 9:
        return False
    matches = SequenceMatcher(None, original, shortened, autojunk=False).get_matching_blocks()
    return sum(block.size for block in matches) * 5 >= len(shortened) * 4


@dataclass(frozen=True)
class ListeningRevision:
    parts: tuple[str, ...]
    editable: frozenset[int]
    minimum: int
    maximum: int

    @classmethod
    def for_draft(cls, text: str, budget: Optional[NarrativeBudget]) -> Optional[ListeningRevision]:
        if (
            budget is None or not budget.listening or budget.language != "zh"
            or budget.operation not in (GenerationOperation.GENERATE, GenerationOperation.REGENERATE)
            or budget.exceeds_absolute_limit(text)
        ):
            return None
        size = _size(text)
        maximum = budget.length.target_max
        if size <= maximum:
            return None
        # Preserve paragraph boundaries, including the existing line endings.
        parts = tuple(re.split(r"(\r?\n(?:[ \t]*\r?\n)*)", text))
        paragraphs = parts[::2]
        eligible = {
            i: _size(p) for i, p in enumerate(paragraphs, 1)
            if 1 < i < len(paragraphs) and 46 <= _size(p) <= 600 and _complete(p)
        }
        # Select longer paragraphs until the editor has enough material to
        # shorten. Keep both ends and all unselected paragraphs byte-for-byte.
        needed = size - maximum
        room = 0
        selected = set()
        for i in sorted(eligible, key=eligible.__getitem__, reverse=True):
            selected.add(i)
            room += eligible[i]
            if room >= (needed + 185) * 2.55 or len(selected) >= 48:
                break
        if room * 4 // 5 < needed:
            return None
        return cls(parts, frozenset(selected), budget.length.target_min, maximum)

    def prompt(self) -> str:
        lines = []
        for i, paragraph in enumerate(self.parts[::2], 1):
            label = f"{i}｜精编至{max(20, int(_size(paragraph) * 0.42))}字" if i in self.editable else "参照"
            lines.append(f"〔{label}〕{paragraph}")
        return (
            "按段精编中文小说。用一个鲜明的动作带出情绪，删去复述和已知解释，长对白保留交锋。"
            "每段压到原来一半以内，保留转折、实际交接或拒绝的动作。\n"
            "示例\n〔27｜精编至23字〕屋里静了好一会儿，掌柜终于抬起头，把手里的地契连同"
            "两封信一并递还给她，压低声音道：“这一趟，我不去了。”\n"
            '对应输出 {"27":"掌柜把地契和两封信还她：“我不去了。”"}\n'
            "下面是待精编的小说。每段独立改写，身份、说话人、日期、物品归属、因果和语气不变，"
            "接上前后原段也须读得通。没有把握可略过该段。\n"
            + "\n".join(lines)
            + "\n只交标有“精编”的段落，键是段号，值是重写后的完整一段。使用成对的中文引号，"
            "句末标点完整。不要抄原段，不增删事实，不拼接相邻段落。只返回一个 JSON 对象。"
        )

    def apply(self, reply: str) -> str:
        """Only replace named paragraphs, then submit the whole draft to the normal gates."""
        original = "".join(self.parts)
        try:
            values = json.loads(reply)
        except (ValueError, RecursionError, TypeError):
            return original
        if not isinstance(values, dict):
            return original
        existing = {_letters(p) for p in self.parts[::2]}
        counts = Counter(_letters(v) for v in values.values() if isinstance(v, str))
        remaining = _size(original)
        parts = list(self.parts)
        for key, value in values.items():
            if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,4}", key):
                continue
            index = int(key)
            if index not in self.editable or not _complete(value):
                continue
            position = 2 * (index - 1)
            before = parts[position]
            if ("“" in before) != ("“" in value):
                continue
            length, revised = _size(before), _size(value)
            if (
                revised >= length or _letters(value) in existing or counts[_letters(value)] > 1
                or normalize_generated_story(value, language="zh") != value
                or not _shortens(before, value)
            ):
                continue
            projected = remaining - length + revised
            if projected < self.minimum:
                continue
            parts[position] = value
            remaining = projected
            if remaining <= self.maximum - 160:
                break
        # A later repair must always receive the original if these edits
        # did not produce a complete, usable candidate.
        return "".join(parts) if remaining <= self.maximum else original
