"""Bind legacy weekly continuations and retries to the source the player actually chose."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.ai.models import GameEvent
from src.ai.story_exceptions import StoryContinuationFailure
from src.api.services.choice_source import require_choice_receipt, require_choice_source
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import STALE, GenerationSnapshot, _attached, _same_chapter
from src.api.services.weekly_enrichment import queue_weekly_enrichment
from src.api.session_store import GameLoopSession
from src.database.singletons import get_game_db
from src.game.weekly_choices import weekly_slot_blocked
from src.game.daily_generation_intent import is_complete_daily_event
from src.game.effects import normalize_gameplay_effects
from src.game.game_loop import GameLoop
from src.utils.legacy_data import strip_retired_wealth_keys
from src.game.state import PlayerState
from src.observability.story_delivery import SubscriberWait, delivery_scope


@dataclass(frozen=True)
class WeeklyChoice:
    event: Optional[GameEvent]
    option_index: Optional[int] = None
    custom_text: Optional[str] = None
    event_id: Optional[str] = None
    revision: Optional[int] = None
    reconnect: bool = False
    source_digest: Optional[str] = None

    @property
    def entry(self) -> str:
        return "weekly_custom_choice" if self.custom_text is not None else "weekly_choice"

    def matches(self, event_id: str, revision: int, *, allow_unversioned: bool = False) -> bool:
        if self.event is not None and (self.event.event_id, self.event.revision) != (
            event_id,
            revision,
        ):
            return False
        if self.event_id is not None or self.revision is not None:
            return (self.event_id, self.revision) == (event_id, revision)
        return allow_unversioned and revision == 1


def _initial_menu(state: PlayerState) -> bool:
    # Every new weekly slot starts at revision one. A bare index or custom
    # action cannot identify its source after a choice, a rewind or a repair.
    return (
        state.week == state.current_round == 0
        and not (state.save_branch or state.round_history or state.decision_history or state.story_history)
        and "0:0" not in state.scene_versions
        and is_complete_daily_event(state.current_event_data)
    )


def saved_weekly_result(
    loop: GameLoop,
    game_id: int,
    session: GameLoopSession,
    request: WeeklyChoice,
) -> dict[str, Any]:
    """A last round by itself does not prove the same action was committed."""
    with loop._daily_mutation_lock:
        if (
            not _attached(loop, session)
            or loop.player_state is None
            or loop.current_event is not None
            or (request.event is None and session.user_id is None)
        ):
            raise EventGenerationConflict(STALE)
        data = get_game_db().load_game_state(game_id)
        if not _attached(loop, session) or not data or not _same_chapter(loop.player_state, PlayerState.from_dict(data)):
            raise EventGenerationConflict(STALE)
        marker = data.get("resume_view") or {}
        history = data.get("round_history") or []
        record = history[-1] if history else {}
        event_id = record.get("event_id")
        revision = record.get("revision")
        result = record.get("choice_result")
        if (
            data.get("current_event_data") is not None
            or marker.get("phase") not in ("result", "summary", "ending")
            or (record.get("week"), record.get("round"))
            != (marker.get("completed_week"), marker.get("completed_round"))
            or not isinstance(event_id, str)
            or not event_id
            or type(revision) is not int
            or not request.matches(
                event_id, revision,
                allow_unversioned=record.get("unversioned_choice") is True and not data.get("save_branch"),
            )
            or bool(record.get("is_custom")) != (request.custom_text is not None)
            or (request.custom_text is not None and record.get("choice") != request.custom_text)
            or record.get("choice_option_index") != request.option_index
            or not isinstance(result, dict)
            or result.get("story_continuation") != record.get("story_continuation")
            or result.get("summary") != record.get("summary")
        ):
            raise EventGenerationConflict(STALE)
        try:
            require_choice_receipt(
                game_id, record, data.get("save_branch"), request.source_digest, bare=request.event_id is None,
            )
        except ValueError:
            # The menu can change between the continuation and the final
            # receipt check. Use the same public conflict as other mismatches.
            raise EventGenerationConflict(STALE) from None
        response = dict(strip_retired_wealth_keys(result))
        for field in ("effects_applied", "effects_requested"):
            response[field] = normalize_gameplay_effects(response.get(field) or {})
        return response


def settle_weekly_choice(
    loop: GameLoop,
    game_id: int,
    session: GameLoopSession,
    request: WeeklyChoice,
    status_callback: Optional[Callable[[str], None]] = None,
    *,
    wait: Optional[SubscriberWait] = None,
) -> dict[str, Any]:
    """Run under the per-game action lock. No candidate prose is streamed before commit."""
    if loop.current_event is None:
        # An event captured before queueing means another subscriber settled it under the lock.
        if wait is not None:
            wait.source = "shared" if request.event is not None else "replayed"
        return saved_weekly_result(loop, game_id, session, request)
    tx = GenerationSnapshot.start(loop, game_id, session)
    if weekly_slot_blocked(tx.source):
        raise EventGenerationConflict(STALE)
    tx.draft._finalizer.defer_post_week_enrichment = True
    event = tx.draft.current_event
    if not _attached(loop, session) or request.reconnect or event is None or event != request.event:
        raise EventGenerationConflict(STALE)
    if not request.matches(
        event.event_id, event.revision,
        allow_unversioned=request.event_id is None and _initial_menu(tx.source),
    ):
        raise ValueError("stale_event_revision")
    require_choice_source(
        game_id, event, tx.source.save_branch, request.source_digest, bare=request.event_id is None,
    )
    if wait is not None:
        wait.source = "generated"
    with (
        delivery_scope(loop, request.entry) as delivery,
        tx.draft.story_service.choice_budget().active(),
    ):
        if request.custom_text is not None:
            result = tx.draft.make_custom_choice(
                custom_text=request.custom_text,
                status_callback=status_callback,
            )
        elif request.option_index is not None:
            result = tx.draft.make_round_choice(
                option_index=request.option_index,
                event_id=request.event_id,
                revision=request.revision,
                status_callback=status_callback,
            )
        else:
            raise EventGenerationConflict(STALE)
        state = tx.draft.player_state
        if state is None or not state.round_history or tx.draft.current_event is not None:
            raise StoryContinuationFailure("无法确认本次选择的结算结果。")
        record = state.round_history[-1]
        record.update(
            event_id=event.event_id,
            revision=event.revision,
            choice_option_index=request.option_index,
            choice_result=deepcopy(result),
        )
        if request.source_digest is not None:
            # Keep the exact menu for verification even after the original
            # snapshot is compacted. The round already contains the story.
            record.update(
                choice_source_digest=request.source_digest,
                options=[option.model_dump() for option in event.options],
                story_date=event.story_date,
            )
            # Verify the same representation the stream will reread before
            # committing. A first response and its replay must agree.
            require_choice_receipt(game_id, record, tx.source.save_branch, request.source_digest)
        # A bare replay can only recover a choice accepted through that same
        # compatibility path. Do not infer it from the index in a new receipt.
        if request.event_id is None:
            record["unversioned_choice"] = True
        if not tx.save(state):
            raise StoryContinuationFailure("选择结果未保存，请稍后重试。")
        delivery.complete_standalone("delivered")
    session.clear_options_cache()
    session.clear_sse_cache()
    if result.get("need_weekly_summary"):
        queue_weekly_enrichment(tx)
    return result
