"""Private prehistory has stable media coordinates outside the playable calendar."""

from typing import Any

from src.api.input_limits import VOICE_TEXT_MAX_CHARS
from src.database.models import StoryArchive

ARCHIVE_WEEK = 1_000_000


def readable_chapters(archive: StoryArchive) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for i, chapter in enumerate(archive.chapters):
        body = chapter["text"]
        if i == len(archive.chapters) - 1 and archive.carry:
            body = body.removesuffix(archive.carry).rstrip()
        # Very long, untitled manuscripts must remain narratable.
        part = 0
        while body:
            end = VOICE_TEXT_MAX_CHARS
            if len(body) > end:
                boundary = body.rfind("\n\n", end // 2, end)
                if boundary >= 0:
                    end = boundary
            title = chapter["title"]
            if part or len(body) > end:
                title += f"（{part + 1}）"
            result.append(
                {
                    "title": title,
                    "summary": chapter["summary"],
                    "event_description": body[:end].strip(),
                    "week": ARCHIVE_WEEK,
                    "round": len(result),
                }
            )
            body = body[end:].lstrip()
            part += 1
    return result
