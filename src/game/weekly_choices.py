"""Identity of a legacy weekly chapter whose choices have not been loaded."""

from __future__ import annotations

import re
from typing import Any, Optional

from config.feature_flags import protect_narrative_candidates
from src.ai.models import GameEvent, RecoverableGameEvent
from src.game.daily_timeline import is_daily_timeline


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
            or (row.get("week"), row.get("round")) == (state.week, state.current_round)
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
