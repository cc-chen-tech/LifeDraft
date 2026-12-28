"""Optional MiniMax word timing, with no transcript in the file cache."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Optional

from src.services.narration_controls import PAUSE_TAG
from src.services.story_tts_provider import WordCues, validated_word_cues


def scene_words(subtitles: object, rendered_text: str, text: str, duration_ms: int) -> WordCues:
    """Translate absolute offsets from all task_continued frames to the displayed text."""
    if not isinstance(subtitles, list):
        return ()
    # Offsets include vocal cues and each character of <#0.42#>. Collapse
    # only inserted tags. If the printed text itself includes a tag, leave it.
    markers = [] if rendered_text.endswith(text) else list(PAUSE_TAG.finditer(rendered_text))
    spoken = PAUSE_TAG.sub("", rendered_text) if markers else rendered_text
    if not spoken.endswith(text):
        return ()
    prefix = len(spoken) - len(text)

    def position(raw: int) -> int:
        return raw - prefix - sum(max(0, min(raw, m.end()) - m.start()) for m in markers)

    previous: Optional[tuple[int, int]] = None
    previous_end = -1.0
    words: list[tuple[int, int]] = []
    cursor = offset = 0
    for segment in subtitles:
        entries = segment.get("timestamped_words") if isinstance(segment, dict) else None
        if not isinstance(entries, list):
            return ()
        for entry in entries:
            if not isinstance(entry, dict):
                return ()
            start, end = entry.get("word_begin"), entry.get("word_end")
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= len(rendered_text)
            ):
                return ()
            start, end = position(start), position(end)
            if end <= 0 or start == end:
                continue
            repeated = previous == (start, end)
            if start < cursor and not repeated:
                return ()
            # Punctuation can be silent. A missing spoken span means a lost
            # subtitle frame, so retain proportional scrolling for this scene.
            gap = text[cursor:start]
            if any(c.isalnum() for c in gap):
                return ()
            offset += len("".join(gap.split()))
            token = "".join(text[start:end].split())
            if any(c.isalnum() for c in token):
                begin, finish = entry.get("time_begin"), entry.get("time_end")
                if (
                    not isinstance(begin, (int, float))
                    or isinstance(begin, bool)
                    or not isinstance(finish, (int, float))
                    or isinstance(finish, bool)
                    or not 0 <= begin < finish <= duration_ms
                ):
                    return ()
                # Pronunciation dictionaries expand a written word into a
                # series of consecutive timing records for exactly that span.
                # A replayed/overlapping subtitle frame is still invalid.
                if repeated:
                    if abs(begin - previous_end) > 1 or finish <= previous_end:
                        return ()
                    previous_end = finish
                    continue
                previous, previous_end = (start, end), finish
                words.append((round(begin), offset))
            else:
                previous = None
            offset += len(token)
            cursor = end
    if any(c.isalnum() for c in text[cursor:]):
        return ()
    return validated_word_cues(words, duration_ms)


def _identity(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_ino, stat.st_size, stat.st_mtime_ns]


def cache_words(rendered: Path, target: Path, paragraphs: list[WordCues]) -> None:
    """Bind numeric cues to this exact MP3 before it is atomically published."""
    if not any(paragraphs):
        return
    try:
        metadata = {"audio": _identity(rendered), "words": paragraphs}
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            path = Path(temp.name)
            try:
                temp.write(json.dumps(metadata, separators=(",", ":")).encode())
                temp.close()
                path.replace(target.with_suffix(".words.json"))
            finally:
                path.unlink(missing_ok=True)
    except OSError:
        # Losing a cache optimization must not discard an already paid-for MP3.
        return


def cached_words(path: Path, durations_ms: list[int]) -> list[WordCues]:
    """Older recordings, replaced files and corrupt metadata have no timing."""
    try:
        metadata = json.loads(path.with_suffix(".words.json").read_bytes())
        if isinstance(metadata, dict) and metadata.get("audio") == _identity(path):
            rows = metadata.get("words")
            if isinstance(rows, list) and len(rows) == len(durations_ms):
                return [validated_word_cues(row, ms) for row, ms in zip(rows, durations_ms)]
    except (OSError, ValueError, RecursionError):
        pass
    return [()] * len(durations_ms)


def join_cast_words(
    clips: list[WordCues], offsets: list[int], sample_rates: list[int], report: bytes
) -> WordCues:
    """Shift cues by the samples actually kept by the dialogue trim filters."""
    if not all(clips) or len(offsets) != len(clips):
        return ()
    if len(clips) == 1:
        return clips[0]
    counts = {
        (int(i), stage): int(samples)
        for stage, i, samples in re.findall(
            rb"astats@(input|head|kept)(\d+)[^\n]*Number of samples:\s*(\d+)", report
        )
    }
    elapsed = 0.0
    joined: list[tuple[int, int]] = []
    for i, words in enumerate(clips):
        try:
            original, head, kept = (counts[i, stage] for stage in (b"input", b"head", b"kept"))
        except KeyError:
            return ()
        rate = sample_rates[i]
        # A silenceremove pass can add one boundary sample when there
        # is no silence to cut. Only allow it at an edge we processed.
        if not rate or min(original, head, kept) <= 0:
            return ()
        if head > original + int(i > 0) or kept > head + int(i < len(clips) - 1):
            return ()
        cut_ms = max(0, original - head) * 1000 / rate
        for ms, index in words:
            joined.append((round(elapsed + max(0, ms - cut_ms)), offsets[i] + index))
        elapsed += kept * 1000 / rate
    return validated_word_cues(joined, round(elapsed))
