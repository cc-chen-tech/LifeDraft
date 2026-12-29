"""Resolve daily story generation requests from persisted event state."""

from dataclasses import dataclass
from typing import Any, Literal, Mapping, Optional, Union

from pydantic import ValidationError

from src.ai.models import GameEvent, RecoverableGameEvent
from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline


RequestedDailyIntent = Literal["ensure_current", "replace_current"]
ResolvedDailyMode = Literal[
    "return_existing",
    "generate_missing",
    "replace_current",
]
PersistedDailyEvent = Optional[Union[GameEvent, Mapping[str, Any]]]


@dataclass(frozen=True)
class DailyGenerationResolution:
    """The operation the backend should execute for the current save slot."""

    requested_intent: RequestedDailyIntent
    resolved_mode: ResolvedDailyMode
    base_event_id: str = ""
    base_revision: int = 0


def _validated_event(value: PersistedDailyEvent) -> Optional[GameEvent]:
    if isinstance(value, GameEvent):
        return value
    if not isinstance(value, Mapping):
        return None
    try:
        return GameEvent.model_validate(dict(value))
    except ValidationError:
        return None


def is_complete_daily_event(value: PersistedDailyEvent) -> bool:
    """Return whether a persisted value is a complete, playable daily story."""

    event = _validated_event(value)
    return bool(
        event
        and event.event_description.strip()
        and len(event.options) >= 2
        and all(option.text.strip() for option in event.options)
    )


def pending_daily_choices(state: Any) -> Optional[RecoverableGameEvent]:
    """Only a versioned current-day event with explicitly empty choices can resume."""
    raw = getattr(state, "current_event_data", None)
    if (
        not isinstance(raw, dict) or raw.get("options") != []
        or raw.keys() != GameEvent.model_fields.keys()
        or not is_daily_timeline(state) or state.timeline_version != 2
        or type(state.timeline.get("day_index")) is not int
        or state.resume_view is not None
        or getattr(state, "_loaded_weekly_slot", None) is not None
        or "pending_weekly" in state.scene_versions
    ):
        return None
    try:
        event = RecoverableGameEvent.model_validate(raw, strict=True)
        timeline = normalize_daily_timeline(state.timeline)
    except (ValueError, TypeError, OverflowError):
        return None
    if (
        not event.event_id.strip() or not event.event_description.strip()
        or event.story_date != timeline["current_date"] or timeline.get("game_over")
        or event.story_date != state.timeline.get("current_date")
    ):
        return None
    return event


def resolve_daily_generation_intent(
    requested_intent: RequestedDailyIntent,
    current_event: PersistedDailyEvent,
) -> DailyGenerationResolution:
    """Route ensure/replace requests without trusting the caller's endpoint choice."""

    if requested_intent not in ("ensure_current", "replace_current"):
        raise ValueError(f"Unsupported daily generation intent: {requested_intent}")

    event = _validated_event(current_event)
    if event is None or not is_complete_daily_event(event):
        return DailyGenerationResolution(
            requested_intent=requested_intent,
            resolved_mode="generate_missing",
        )

    resolved_mode: ResolvedDailyMode = (
        "return_existing"
        if requested_intent == "ensure_current"
        else "replace_current"
    )
    return DailyGenerationResolution(
        requested_intent=requested_intent,
        resolved_mode=resolved_mode,
        base_event_id=event.event_id,
        base_revision=event.revision,
    )
