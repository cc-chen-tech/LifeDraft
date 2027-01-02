"""Candidate-first replacement of the one mutable event for the current day."""

from __future__ import annotations

import uuid
from copy import deepcopy
from threading import RLock
from typing import Any, Optional

from src.ai.models import GameEvent
from src.ai.story_rewriter import RevisionTracker
from src.game.story_edit import StoryEdit, StoryEditConflict, require_source_event
from src.game.story_scene_version import mark_scene_replacement
from src.observability.story_policy_shadow import shadow_source


def _require_current(loop: Any) -> GameEvent:
    current: Optional[GameEvent] = getattr(loop, "current_event", None)
    if current is None:
        raise ValueError("No current daily event")
    return current


def _mutation_lock(loop: Any) -> Any:
    lock = getattr(loop, "_daily_mutation_lock", None)
    if lock is None:
        lock = RLock()
        setattr(loop, "_daily_mutation_lock", lock)
    return lock


def _restore_state(loop: Any, original_state: Any, original: GameEvent) -> None:
    for field_name in type(loop.player_state).model_fields:
        setattr(
            loop.player_state,
            field_name,
            deepcopy(getattr(original_state, field_name)),
        )
    loop.current_event = original.model_copy(deep=True)


def _invalidate_replaced_prefetch(loop: Any, original: GameEvent) -> None:
    # Fence only the version we actually replaced. Failed replacements leave
    # both the reader's event and its speculative job available for retry.
    game_id = getattr(loop, "game_id", None)
    if game_id is not None:
        from src.services.daily_recommended_prefetch import (
            invalidate_daily_recommended_prefetch_for_event,
        )

        invalidate_daily_recommended_prefetch_for_event(
            game_id=game_id, event_id=original.event_id, revision=original.revision,
        )


def _commit_candidate(
    loop: Any,
    original: GameEvent,
    candidate: GameEvent,
    edit: StoryEdit,
    persist_callback: Any = None,
) -> GameEvent:
    if not candidate.event_description or len(candidate.options) < 2:
        raise ValueError("invalid_daily_event_candidate")
    require_source_event(original, loop.player_state.current_event_data)
    if loop.current_event != original or (
        original.story_date and loop.player_state.timeline.get("current_date") != original.story_date
    ):
        raise StoryEditConflict("stale_story_edit")
    committed = candidate.model_copy(deep=True)
    committed.event_id = original.event_id
    committed.revision = original.revision + 1
    committed.story_date = original.story_date
    staged = loop.player_state.model_copy(deep=True)
    staged.current_event_data = committed.model_dump()
    mark_scene_replacement(staged)
    staged.last_story_rewrite = edit.receipt(original, committed.event_description)
    staged.resume_view = None
    if persist_callback is not None and not persist_callback(staged):
        raise RuntimeError("daily_event_persistence_failed")
    for field_name in type(staged).model_fields:
        setattr(loop.player_state, field_name, getattr(staged, field_name))
    loop.current_event = committed
    _invalidate_replaced_prefetch(loop, original)
    return committed


def regenerate_daily_event_atomically(
    loop: Any,
    *,
    persist_callback: Any = None,
    operation_id: Optional[str] = None,
    **generation_kwargs: Any,
) -> GameEvent:
    """Generate a full candidate while keeping the current event recoverable."""
    with _mutation_lock(loop):
        original = _require_current(loop).model_copy(deep=True)
        original_state = loop.player_state.model_copy(deep=True)
        require_source_event(original, original_state.current_event_data)
        if original.story_date and original_state.timeline.get("current_date") != original.story_date:
            raise StoryEditConflict("stale_daily_event_replacement")
        replacement_operation_id = operation_id or uuid.uuid4().hex
        loop._active_daily_replacement_operation_id = replacement_operation_id
        try:
            with shadow_source("daily_regenerate"):
                candidate: Optional[GameEvent] = loop.generate_round_event(
                    force_regenerate=True,
                    operation_id=replacement_operation_id,
                    **generation_kwargs,
                )
            if candidate is None:
                raise ValueError("invalid_daily_event_candidate")
            if not candidate.event_description or len(candidate.options) < 2:
                raise ValueError("invalid_daily_event_candidate")
            if loop.player_state.timeline != original_state.timeline:
                raise ValueError("stale_daily_event_replacement")
            if (
                getattr(loop, "_active_daily_replacement_operation_id", None)
                != replacement_operation_id
            ):
                raise ValueError("stale_daily_event_replacement_operation")
            original_event_data = original_state.current_event_data or {}
            if (
                original_event_data.get("event_id") != original.event_id
                or int(original_event_data.get("revision") or 0) != original.revision
            ):
                raise ValueError("stale_daily_event_replacement_version")

            committed = candidate.model_copy(deep=True)
            committed.event_id = original.event_id
            committed.revision = original.revision + 1
            committed.story_date = original.story_date
            loop.current_event = committed
            loop.player_state.current_event_data = committed.model_dump()
            mark_scene_replacement(loop.player_state)
            loop.player_state.resume_view = None
            if persist_callback is not None and not persist_callback(loop.player_state):
                raise RuntimeError("daily_event_persistence_failed")
            _invalidate_replaced_prefetch(loop, original)
            return committed
        except Exception:
            _restore_state(loop, original_state, original)
            raise
        finally:
            if (
                getattr(loop, "_active_daily_replacement_operation_id", None)
                == replacement_operation_id
            ):
                loop._active_daily_replacement_operation_id = None


def rewrite_daily_event_atomically(
    loop: Any,
    *,
    full_story: str,
    segment_to_replace: Optional[str],
    user_instruction: str,
    language: str,
    event_id: Optional[str] = None,
    revision: Optional[int] = None,
    request_id: Optional[str] = None,
    persist_callback: Any = None,
) -> GameEvent:
    """Rewrite prose, regenerate matching options, then commit both together."""
    with _mutation_lock(loop):
        if loop.current_event is None:
            raise StoryEditConflict("stale_story_edit")
        original: GameEvent = loop.current_event.model_copy(deep=True)
        state = loop.player_state
        if original.story_date and state.timeline.get("current_date") != original.story_date:
            raise StoryEditConflict("stale_story_edit")
        edit = StoryEdit(
            full_story, segment_to_replace, user_instruction, language, event_id, revision, request_id
        )
        if edit.is_replay(original, state):
            return original
        tracker = RevisionTracker.for_edit(
            loop.ai_generator,
            language,
            daily=True,
            original_story=original.event_description, state=state,
        )
        rewritten = loop.ai_generator.rewrite_story_segment(
            generation_tracker=tracker,
            full_story=original.event_description,
            segment_to_replace=edit.target,
            user_instruction=user_instruction,
            character_settings=deepcopy(state.character_settings),
            story_context=_daily_story_context(state, language),
            player_state=state.to_dict(),
            language=language,
        )
        options_event = loop.ai_generator.generate_options_only(
            generation_tracker=tracker,
            story_description=rewritten,
            player_state=state.to_dict(),
            character_settings=deepcopy(state.character_settings),
            language=language,
        )
        candidate = GameEvent(
            event_description=rewritten,
            published_chapter_length=original.published_chapter_length,
            options=[option.model_copy(deep=True) for option in options_event.options],
        )
        return _commit_candidate(loop, original, candidate, edit, persist_callback=persist_callback)


def _daily_story_context(player_state: Any, language: str = "zh") -> str:
    from src.game.prior_narrative import prior_context

    records = getattr(player_state, "day_history", [])[-5:]
    background = prior_context(
        getattr(player_state, "prior_narrative", None),
        int((getattr(player_state, "timeline", None) or {}).get("day_index", 0)), language,
    )
    history = "\n".join(
        str(record.get("event_description") or record.get("summary") or "")
        for record in records
        if isinstance(record, dict)
    )
    return "\n".join(filter(None, (background, history)))
