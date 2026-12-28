"""Lossless, ordered input windows for the life-summary reduction."""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Optional

EVIDENCE_MAX_CHARS = 24_000


@dataclass(frozen=True)
class Evidence:
    start_week: int
    end_week: int
    text: str
    # Bind reductions to their exact sources even when the model returns identical text.
    sources: tuple[str, ...] = ()
    fragment: str = ""
    days: Optional[tuple[int, int]] = None

    @property
    def elapsed_days(self) -> int:
        if self.days is None:
            return (self.end_week - self.start_week + 1) * 7
        return self.days[1] - self.days[0] + 1


def range_label(start: int, end: int) -> str:
    return f"第{start}周" if start == end else f"第{start}-{end}周"


def chapter(item: Mapping[str, object]) -> Evidence:
    week = item.get("week")
    number = week + 1 if isinstance(week, int) else 1
    label = range_label(number, number)
    day = item.get("day_index")
    if isinstance(day, int):
        label += f"第{day + 1}天"
        if item.get("story_date"):
            label += f"（{item['story_date']}）"
    elif isinstance(turn := item.get("round"), int):
        label += f"第{turn + 1}回合"
    for key, name in (("story_text", "事件"), ("choice_text", "选择"), ("transition_text", "转场")):
        value = item.get(key)
        if isinstance(value, str) and value:
            label += f"；{name}：{value}"
    return Evidence(number, number, label, days=(day, day) if isinstance(day, int) else None)


def _fragments(entry: Evidence) -> Iterator[Evidence]:
    # Split only when a single chapter cannot fit. Keep punctuation, whitespace
    # and any unbroken string verbatim, including the very last character.
    text, start = entry.text, 0
    # Position belongs to the prompt, outside the original payload. Two identical
    # passages in different positions must still be processed independently.
    label = text[:64].partition("；")[0]

    def fragment(end: int) -> Evidence:
        return Evidence(
            entry.start_week,
            entry.end_week,
            text[start:end],
            days=entry.days,
            fragment=f"原章节位置为{label}，本段从第{start + 1}个字符开始。位置仅用于排序。",
        )

    while len(text) - start > EVIDENCE_MAX_CHARS:
        # Balance the last two fragments when a hard cut would leave only a
        # short tail (possibly just punctuation) with no usable context.
        remaining = len(text) - start
        size = remaining // 2 if remaining < EVIDENCE_MAX_CHARS * 5 // 4 else EVIDENCE_MAX_CHARS
        stop = start + size
        floor = stop - size // 4
        boundary = max(text.rfind(c, floor, stop) for c in "\n。！？!?")
        end = boundary + 1 if boundary >= floor else stop
        yield fragment(end)
        start = end
    yield fragment(len(text))


def pack(entries: Iterable[Evidence]) -> list[Evidence]:
    parts: list[Evidence] = []
    group: list[Evidence] = []
    used = 0

    def flush() -> None:
        parts.append(
            Evidence(
                group[0].start_week,
                group[-1].end_week,
                "\n".join(e.text for e in group),
                tuple(key for e in group for key in e.sources),
                days=(
                    (group[0].days[0], group[-1].days[1])
                    if group[0].days and group[-1].days
                    else None
                ),
            )
        )
        group.clear()

    for entry in entries:
        if group and used + 1 + len(entry.text) > EVIDENCE_MAX_CHARS:
            flush()
            used = 0
        if len(entry.text) > EVIDENCE_MAX_CHARS:
            parts.extend(_fragments(entry))
        else:
            used += len(entry.text) + bool(group)
            group.append(entry)
    if group:
        flush()
    return parts


def split_history(history: Sequence[Mapping[str, object]]) -> list[Evidence]:
    return pack(chapter(item) for item in history)
