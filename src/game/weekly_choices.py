"""Identity of a legacy weekly chapter whose choices have not been loaded."""

from __future__ import annotations

import re
from typing import Any, Optional

from config.feature_flags import protect_narrative_candidates
from src.ai.models import GameEvent, RecoverableGameEvent
from src.game.daily_timeline import is_daily_timeline, weekly_slot
from src.services.life_history import weekly_originals


def _has_weekly_replacement(state: Any, slot: tuple[int, int], old: dict[str, Any]) -> bool:
    """Only a distinct current menu or a later, unwithdrawn draft can resume."""
    current = getattr(state, "current_event_data", None)
    if not isinstance(current, dict):
        history = getattr(state, "round_history", None)
        current = history[-1] if isinstance(history, list) and history else None
        # The generator only resumes the last chapter with the exact cursor.
        if (
            not isinstance(current, dict) or current.get("status", "committed") != "committed"
            or (current.get("week"), current.get("round")) != slot
            or not isinstance(current.get("event_description"), str)
            or len(current["event_description"].strip()) <= 100
        ):
            return False
    elif not current.get("options"):
        return False
    old_id, new_id = old.get("event_id"), current.get("event_id")
    if isinstance(old_id, str) and old_id.strip() and isinstance(new_id, str) and new_id.strip():
        return old_id.strip() != new_id.strip() or (
            type(old.get("revision")) is int and type(current.get("revision")) is int
            and current["revision"] > old["revision"] > 0
        )
    # Some old decisions kept only the first 200 characters plus "...".
    # Neither an absent ID nor an omitted excerpt establishes a new draft.
    body = weekly_originals(current)[0].strip()
    original = weekly_originals(old)[0].strip()
    if original:
        return bool(body) and body != original
    excerpt = old.get("event")
    if not isinstance(excerpt, str):
        return False
    prefix = excerpt.strip().removesuffix("...").strip()
    return bool(body and prefix) and not body.startswith(prefix)


def _on_weekly_day(state: Any, slot: tuple[int, int]) -> bool:
    """Check the original week only on the calendar day projected from that exact slot."""
    from src.game.daily_timeline import legacy_position_day_index
    from src.game.pending_weekly_scene import pending_weekly_scene

    if state.timeline.get("day_index") != legacy_position_day_index(*slot):
        return False
    if getattr(state, "_loaded_weekly_slot", None) == slot:
        return True
    marker = pending_weekly_scene({
        "timeline": state.timeline, "scene_versions": getattr(state, "scene_versions", None),
    })
    return marker is not None and marker.physical == slot


def weekly_slot_blocked(state: Any) -> bool:
    """A settled weekly choice is never a draft, even if its menu disappeared."""
    if state is None:
        return False
    slot = weekly_slot(getattr(state, "week", None), getattr(state, "current_round", None))
    if slot is None or (is_daily_timeline(state) and not _on_weekly_day(state, slot)):
        return False
    # The original record and its two mirrors can outlive one another. Plain
    # text alone does not prove a choice. Legacy history omitted default zeros.
    for key in ("round_history", "decision_history", "story_history"):
        rows = getattr(state, key, None)
        if not isinstance(rows, list):
            continue
        for row in reversed(rows):
            if not isinstance(row, dict) or weekly_slot(row.get("week", 0), row.get("round", 0)) != slot:
                continue
            if row.get("status") == "superseded":
                if not _has_weekly_replacement(state, slot, row):
                    return True
                continue
            _, continuation, choice = weekly_originals(row)
            index, result = row.get("choice_option_index"), row.get("choice_result")
            if (
                choice or continuation or row.get("is_custom") is True
                or (type(index) is int and index >= 0)
                or (isinstance(result, dict) and bool(result))
            ):
                return True
    return False


def conflicting_weekly_menu(previous: Any, state: Any) -> bool:
    """A version can identify only one set of playable actions in a chapter."""
    if not isinstance(previous, dict) or is_daily_timeline(previous) or is_daily_timeline(state):
        return False
    before, after = previous.get("current_event_data"), state.current_event_data
    if not isinstance(before, dict) or not isinstance(after, dict) or before == after:
        return False
    try:
        # Match PlayerState's integer coercion for string coordinates. A
        # timeline_version marker alone does not make a saved game daily.
        slot = weekly_slot(previous.get("week", 0), previous.get("current_round", 0))
        if slot != (state.week, state.current_round):
            return False
        old = GameEvent.model_validate(before)
        new = GameEvent.model_validate(after)
    except ValueError:
        # Missing menus have a separate recovery path. Do not label them as
        # competing publications or block restoration of a verified original.
        return False

    if new.event_id == old.event_id:
        if new.revision != old.revision:
            return new.revision < old.revision
    elif new.revision != 1 or state.week or state.current_round or state.save_branch:
        return False
    # A new ID alone cannot invalidate a bare first-round index.
    return (
        old.options != new.options
        or old.event_description.strip() != new.event_description.strip()
    )


def weekly_choices_pending(state: Any) -> bool:
    """Protect a stored weekly body when its in-memory menu is missing."""
    raw = getattr(state, "current_event_data", None)
    return (
        isinstance(raw, dict) and bool(raw.get("event_description"))
        and not is_daily_timeline(state) and getattr(state, "timeline_version", None) != 2
        and protect_narrative_candidates(getattr(state, "game_id", None))
    )


def weekly_source(state: Any, *, loaded: Optional[dict[str, Any]] = None) -> Optional[RecoverableGameEvent]:
    raw = getattr(state, "current_event_data", None)
    if not isinstance(raw, dict) or raw.get("options") != []:
        return None
    if not weekly_choices_pending(state):
        # Only the first in-memory projection of a physical weekly save.
        if not getattr(state, "_loaded_weekly_slot", None) or not protect_narrative_candidates(
            getattr(state, "game_id", None)
        ):
            return None
        from src.game.pending_weekly_scene import pending_weekly_scene

        marker = pending_weekly_scene(state.to_dict())
        if marker is None or marker.physical != state._loaded_weekly_slot:
            return None
        if loaded is not None:
            original = loaded.get("current_event_data")
            if not isinstance(original, dict) or "event_id" not in original or "revision" not in original:
                return None
    if (
        "event_id" not in raw or "revision" not in raw
        or raw.keys() - GameEvent.model_fields.keys()
        or getattr(state, "resume_view", None) is not None
        or getattr(state, "current_round", None) not in range(3)
    ):
        return None
    try:
        event = RecoverableGameEvent.model_validate(raw, strict=True)
    except ValueError:
        return None
    if (
        not event.event_id.strip() or not event.event_description.strip()
        or any(
            not isinstance(row, dict) or row.get("event_id") == event.event_id
            or weekly_slot(row.get("week"), row.get("round")) == (state.week, state.current_round)
            for row in (*state.round_history, *state.decision_history, *state.story_history)
        )
    ):
        return None
    return event


def weekly_body_complete(text: str, language: str) -> bool:
    """A fragment, open sentence or isolated token cannot authorize a fresh menu."""
    from src.ai.budgets import measure_narrative_length
    from src.ai.narrative_body import is_plain_narrative
    from src.ai.text_quality import validate_narrative_quality

    return bool(
        is_plain_narrative(text)
        and measure_narrative_length(re.sub(r"\W+", " ", text), language) > 1
        and all(text.count(left) == text.count(right) for left, right in ("“”", "「」", "『』"))
        and text.count('"') % 2 == 0
        and re.search(r"""[。！？.!?][”’"'」』）)]*$""", text.rstrip())
        and "internal_state_leak" not in validate_narrative_quality(text, language=language, perspective="third")
    )
