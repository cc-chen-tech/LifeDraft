"""Identity and range checks shared by current-story edits."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional

from src.ai.models import EventOption, GameEvent
from src.game.daily_timeline import is_daily_timeline, migrate_legacy_state, weekly_slot


class StoryEditConflict(ValueError):
    """An edit no longer belongs to the current story."""


class InvalidStoryEdit(ValueError):
    """An edit did not identify a single non-empty range."""


def selection_bounds(full_story: str, segment: str) -> tuple[str, str]:
    """Return the exact immutable prefix and suffix, counting overlapping matches."""
    start = full_story.find(segment)
    if not segment.strip() or start < 0 or full_story.find(segment, start + 1) >= 0:
        raise InvalidStoryEdit("invalid_story_selection")
    return full_story[:start], full_story[start + len(segment) :]


def story_source_digest(event: GameEvent, save_branch: Optional[str] = None) -> str:
    """Digest only the exact playable source, before any regeneration work.

    Match storySource.ts. GameEvent validates effect deltas as integers. Encode
    maps as ordered pairs so numeric names and JSON key order cannot interfere.
    """
    def pairs(fields: dict[str, Any]) -> list[list[Any]]:
        return [
            [name, pairs(value) if isinstance(value, dict) else value]
            for name, value in sorted(fields.items(), key=lambda item: item[0].encode("utf-16-be"))
        ]

    source = [
        event.event_id, event.revision, event.story_date, event.event_description,
        [[opt.text, opt.likely_choice, opt.transition_text, pairs(opt.effects)] for opt in event.options],
    ]
    # A restored save can have the exact same event and options. Preserve the
    # original digest for unbranched saves and older clients.
    if save_branch:
        source.append(save_branch)
    return hashlib.sha256(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def require_source_event(event: GameEvent, saved: Any) -> None:
    """Old weekly snapshots may predate event ids, dates and revisions."""
    if (
        not isinstance(saved, dict)
        or saved.get("event_description", saved.get("story_text")) != event.event_description
        or saved.get("event_id", event.event_id) != event.event_id
        or saved.get("revision", event.revision) != event.revision
        or saved.get("story_date", event.story_date) != event.story_date
        or saved.get("published_chapter_length") != event.published_chapter_length
    ):
        raise StoryEditConflict("stale_story_edit")
    if "options" in saved or event.story_date:
        try:
            choices = [EventOption.model_validate(option) for option in saved["options"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise StoryEditConflict("stale_story_edit") from exc
        if choices != event.options:
            raise StoryEditConflict("stale_story_edit")


def require_source_snapshot(event: GameEvent, snapshot: Any, source: Any) -> None:
    """Scope edits to one slot, including pre-versioned weekly saves."""
    if not isinstance(snapshot, dict):
        raise StoryEditConflict("stale_story_edit")
    if is_daily_timeline(snapshot) != is_daily_timeline(source):
        # A first load upgrades the loop without writing a snapshot. Rebuild
        # exactly that projection both before inference and under the write lock.
        slot = weekly_slot(snapshot.get("week", 0), snapshot.get("current_round", 0))
        if (
            not is_daily_timeline(source)
            or getattr(source, "_loaded_weekly_slot", None) != slot
            or (source.week, source.current_round) != slot
            or snapshot.get("timeline_version") == 2
        ):
            raise StoryEditConflict("stale_story_edit")
        snapshot = migrate_legacy_state(snapshot)
    require_source_event(event, snapshot.get("current_event_data"))
    if is_daily_timeline(snapshot):
        timeline = snapshot["timeline"]
        if (
            timeline.get("current_date") != event.story_date
            or any(
                timeline.get(key) != source.timeline.get(key)
                for key in ("current_date", "day_index", "start_date")
            )
        ):
            raise StoryEditConflict("stale_story_edit")
    elif weekly_slot(snapshot.get("week", 0), snapshot.get("current_round", 0)) != (source.week, source.current_round):
        raise StoryEditConflict("stale_story_edit")


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class StoryEdit:
    full_story: str
    segment_to_replace: Optional[str]
    user_instruction: str
    language: str
    event_id: Optional[str] = None
    revision: Optional[int] = None
    request_id: Optional[str] = None

    @property
    def target(self) -> str:
        # Old clients send "" when the entire chapter is selected.
        return self.segment_to_replace or self.full_story

    def _identity(self) -> dict[str, str]:
        payload = _digest(
            self.event_id,
            self.revision,
            self.full_story,
            self.target,
            self.user_instruction,
            self.language,
        )
        return {
            "request": _digest("id", self.request_id) if self.request_id else payload,
            "payload": payload,
        }

    def receipt(self, original: GameEvent, rewritten_story: str) -> dict[str, str]:
        return {
            **self._identity(),
            "result": _digest(original.event_id, original.revision + 1, rewritten_story),
        }

    def is_replay(self, current: Optional[GameEvent], state: Any) -> bool:
        if (self.event_id is None) != (self.revision is None) or not self.user_instruction.strip():
            raise InvalidStoryEdit("invalid_story_edit")
        if current is None:
            if self.event_id is not None or self.request_id is not None:
                raise StoryEditConflict("stale_story_edit")
        else:
            require_source_event(current, state.current_event_data)
            previous = state.last_story_rewrite
            identity = self._identity()
            if previous and identity["request"] == previous.get("request"):
                if previous.get("payload") != identity["payload"] or previous.get(
                    "result"
                ) != _digest(current.event_id, current.revision, current.event_description):
                    raise StoryEditConflict("conflicting_story_edit")
                return True
            if self.full_story != current.event_description or (
                self.event_id is not None
                and (self.event_id != current.event_id or self.revision != current.revision)
            ):
                raise StoryEditConflict("stale_story_edit")
        selection_bounds(self.full_story, self.target)
        return False
