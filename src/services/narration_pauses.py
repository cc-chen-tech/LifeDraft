"""Match explicit pause markers to measured silent gaps, never to spoken samples."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from src.services.narration_controls import PAUSE_TAG
from src.services.story_tts_provider import WordCues, validated_word_cues


@dataclass(frozen=True)
class PauseEdit:
    offset: int  # first non-space character after the tag in the displayed paragraph
    start_ms: int
    end_ms: int
    target_ms: int


def edits(report: bytes, rendered: str, text: str, words: WordCues) -> list[PauseEdit]:
    """Only use an interior, unambiguous gap next to the expected word boundary."""
    plain = PAUSE_TAG.sub("", rendered)
    if not words or not plain.endswith(text) or rendered.endswith(text):
        return []
    gaps = []
    for end, duration in re.findall(
        rb"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)", report
    ):
        stop = round(float(end) * 1000)
        start = stop - round(float(duration) * 1000)
        if start > 0:
            gaps.append((start, stop))
    result: list[PauseEdit] = []
    prefix = len(plain) - len(text)
    for marker in PAUSE_TAG.finditer(rendered):
        left = PAUSE_TAG.sub("", rendered[:marker.start()])[prefix:]
        offset = len("".join(left.split()))
        index = next((i for i, (_, pos) in enumerate(words) if pos >= offset), None)
        if not index:
            continue
        previous, following = words[index - 1][0], words[index][0]
        last_used = result[-1].end_ms if result else 0
        candidates = [
            (start, stop) for start, stop in gaps
            if start > max(last_used, previous + 20) and start < following + 120
            and following - 240 <= stop <= following + 450
            and (index + 1 >= len(words) or stop < words[index + 1][0] + 100)
        ]
        if len(candidates) != 1:
            continue
        start, stop = candidates[0]
        target = round(float(marker.group(1)) * 1000)
        if abs(stop - start - target) > 3:
            result.append(PauseEdit(offset, start, stop, target))
    return result


def pause_filter(cuts: list[PauseEdit]) -> str:
    """Retain a 5 ms margin on each side, and concatenate in one encode."""
    cursor, parts, filters = 0, [], []
    for i, cut in enumerate(cuts):
        filters.append(
            f"[0:a]atrim=start={cursor/1000:.3f}:end={(cut.start_ms+5)/1000:.3f},"
            f"asetpts=PTS-STARTPTS[a{i}]"
        )
        filters.append(
            f"anullsrc=r=32000:cl=mono,atrim=duration={(cut.target_ms-10)/1000:.3f}[s{i}]"
        )
        parts.extend([f"[a{i}]", f"[s{i}]"])
        cursor = cut.end_ms - 5
    filters.append(f"[0:a]atrim=start={cursor/1000:.3f},asetpts=PTS-STARTPTS[tail]")
    filters.append(f"{''.join(parts)}[tail]concat=n={len(parts)+1}:v=0:a=1[output]")
    return ";".join(filters)


def adjusted_words(cuts: list[PauseEdit], words: WordCues, duration_ms: int) -> Optional[WordCues]:
    adjusted = [
        (time + sum(c.target_ms - (c.end_ms - c.start_ms) for c in cuts if c.offset <= index), index)
        for time, index in words
    ]
    return validated_word_cues(adjusted, duration_ms) or None
