"""Identity of a legacy weekly chapter whose choices have not been loaded."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Optional

from config.feature_flags import protect_narrative_candidates
from src.ai.models import GameEvent, RecoverableGameEvent
from src.game.daily_timeline import is_daily_timeline, weekly_slot
from src.game.weekly_records import weekly_history_blocks

if TYPE_CHECKING:
    from src.game.state import PlayerState


def _on_weekly_day(state: Any, slot: tuple[int, int]) -> bool:
    """Check the original week only on the calendar day projected from that exact slot."""
    from src.game.daily_timeline import legacy_position_day_index
    from src.game.pending_weekly_scene import pending_weekly_scene

    if state.timeline.get("day_index") != legacy_position_day_index(*slot):
        return False
    if slot in (getattr(state, "_loaded_weekly_slot", None), getattr(state, "projected_weekly_slot", None)):
        return True
    marker = pending_weekly_scene({
        "timeline": state.timeline, "scene_versions": getattr(state, "scene_versions", None),
    })
    return marker is not None and marker.physical == slot


def weekly_slot_blocked(state: Any, *, checking_publication: bool = False) -> bool:
    """A settled weekly choice is never a draft, even if its menu disappeared."""
    if state is None:
        return False
    slot = weekly_slot(getattr(state, "week", None), getattr(state, "current_round", None))
    if slot is None or (is_daily_timeline(state) and not _on_weekly_day(state, slot)):
        return False
    return weekly_history_blocks(state, slot, checking_publication=checking_publication)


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
    if not event.event_id.strip() or not event.event_description.strip():
        return None
    slot = state.week, state.current_round
    if weekly_history_blocks(state, slot):
        return None
    # A same-slot draft does not record an answer. Keep the source identity
    # so restore_weekly_choices can verify the exact prior publication.
    for rows in (state.round_history, state.decision_history, state.story_history):
        for row in rows:
            if not isinstance(row, dict):
                return None
            if row.get("event_id") == event.event_id and weekly_slot(row.get("week"), row.get("round")) != slot:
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


def valid_published_menu(
    event: GameEvent, language: str, *, calendar: Optional[PlayerState] = None,
) -> bool:
    """Check the original format only after the exact prior publication is found."""
    from src.ai.option_generator import published_option_key

    keys = {published_option_key(o.text) for o in event.options}
    if (
        not keys or not all(keys) or len(keys) != len(event.options)
        or not all(o.effects for o in event.options)
    ):
        return False
    if calendar is not None:
        # A weekly menu can lack daily transitions. Only its own projected
        # slot and original story may retain that format, never a later day.
        from src.game.pending_weekly_scene import pending_weekly_scene
        from src.game.story_scene_version import scene_version_key

        timeline = calendar.timeline or {}
        marker = pending_weekly_scene({"timeline": timeline, "scene_versions": calendar.scene_versions})
        if not (
            marker and marker.physical == (calendar.week, calendar.current_round)
            and marker.day_index == timeline.get("day_index")
            and marker.story_date == event.story_date
            and marker.original_key == scene_version_key(event.model_dump(), event.story_date)
        ):
            return (
                len(event.options) == 3 and sum(o.likely_choice for o in event.options) == 1
                and all(published_option_key(o.transition_text or "") for o in event.options)
            )
    return weekly_body_complete(event.event_description, language)
