"""Persist only settled-day enrichment and recovery markers from delayed workers."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from typing import Any, Iterator

from fastapi import HTTPException
from sqlalchemy.orm import Session

from config.feature_flags import get_feature
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import GenerationSnapshot, _same_chapter, _saved_state
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from src.game.daily_enrichment import (
    apply_daily_enrichment, four_week_declines, four_week_key, merge_four_week_declines,
    summary_source, summary_window,
)
from src.game.daily_timeline import is_daily_timeline
from src.game.game_loop import GameLoop
from src.game.period_summaries import needs_period_repair, stored_period, store_period
from src.game.state import PlayerState


def _merge_worker_results(saved: PlayerState, worker: PlayerState) -> None:
    """Apply the recorded extraction to the locked state, preserving concurrent facts."""
    for target, record in zip(saved.day_history, worker.day_history):
        status = record.get("postprocessing_status")
        if status not in ("complete", "failed"):
            continue
        completed = target.get("postprocessing_status") == "complete"
        if completed and not needs_period_repair(saved, target):
            continue
        if not completed:
            receipt = record.get("postprocessing")
            existing = target.get("postprocessing")
            if existing and existing != receipt:
                raise StaleGameState("conflicting_daily_enrichment")
            if not existing and isinstance(receipt, dict) and "entities_materialized" in receipt:
                apply_daily_enrichment(
                    saved,
                    target,
                    deepcopy(receipt["narrative"]),
                    deepcopy(receipt["world"]),
                    deepcopy(receipt["entities"]),
                )
            target["postprocessing_status"] = status
            if status == "failed":
                target["postprocessing_error"] = record.get("postprocessing_error", "")
            else:
                target.pop("postprocessing_error", None)
        # A missing period never authorizes replay or downgrade of an
        # already accepted day from another session.
        for field in ("four_week_summaries", "yearly_summaries"):
            history = getattr(saved, field)
            end = record.get("day_index")
            yearly = field == "yearly_summaries"
            if type(end) is not int or stored_period(history, end, yearly) is not None:
                continue
            item = stored_period(getattr(worker, field), end, yearly)
            if item is None:
                continue
            start = max(0, end + 1 - (365 if yearly else 28))
            current = summary_source(*summary_window(saved, start, end, yearly), yearly)
            source = summary_source(*summary_window(worker, start, end, yearly), yearly)
            if current != source:
                raise StaleGameState("changed_period_summary_source")
            store_period(history, item)
            if not yearly:
                saved.four_week_rejections.pop(str(end), None)


def _same_four_week_window(
    saved: PlayerState, worker: PlayerState, language: str, end: int, key: str,
) -> bool:
    if (
        not is_daily_timeline(saved) or saved.timeline_version != 2 or saved.save_branch != worker.save_branch
        or (saved.timeline or {}).get("start_date") != (worker.timeline or {}).get("start_date")
        or stored_period(saved.four_week_summaries, end, False) is not None
    ):
        return False
    days, periods = summary_window(saved, end - 27, end, False)
    if not any(day.get("day_index") == end and day.get("postprocessing_status") == "complete"
               and "long_term" in (day.get("summary_milestones") or [])
               and "yearly" not in (day.get("summary_milestones") or []) for day in days):
        return False
    return four_week_key(saved, language, end, summary_source(days, periods, False)) == key


def _fill_held_period(saved: PlayerState, worker: PlayerState, loop: GameLoop) -> bool:
    """Only an in-flight approved result can fill the locked window after the player moved on."""
    approved = getattr(loop, "_approved_period", None)
    if not approved or not get_feature("four_week_retry_limit"):
        return False
    key, item = approved
    end = item["end_day"]
    if (
        len(four_week_declines(saved, end, key)) != 2
        or stored_period(worker.four_week_summaries, end, False) != item
        or not _same_four_week_window(saved, worker, loop.language, end, key)
    ):
        return False
    store_period(saved.four_week_summaries, item)
    saved.four_week_rejections.pop(str(end), None)
    return True


def save_daily_enrichment(loop: GameLoop, game_id: int) -> bool:
    """Never replace a player's current chapter with a detached worker's state."""
    with loop._daily_mutation_lock:
        state = loop.player_state
        if state is None or loop.game_id != game_id or not is_daily_timeline(state):
            return False
        candidate = state.model_copy(deep=True)
        pending = getattr(loop, "_pending_period", None)
        if pending is not None and isinstance(pending.result, dict):
            store_period(candidate.four_week_summaries, pending.result)
            candidate.four_week_rejections.pop(str(pending.result["end_day"]), None)
        period_only = False

        def guard(db: Session) -> bool:
            nonlocal period_only
            saved = _saved_state(db, game_id)
            # Retirement can cancel this result while SQLite waits for a writer.
            if pending is not None and not pending.current(loop._period_cancelled):
                return False
            if _same_chapter(candidate, saved):
                if pending is not None and not isinstance(pending.result, dict):
                    # Charge only this rejection, never counters copied from a stale worker.
                    end, attempt = pending.result
                    if not _same_four_week_window(saved, candidate, loop.language, end, pending.key):
                        return False
                    merge_four_week_declines(saved, end, pending.key, [attempt])
                else:
                    _merge_worker_results(saved, candidate)
            elif _fill_held_period(saved, candidate, loop):
                period_only = True
            else:
                return False
            for field in type(candidate).model_fields:
                setattr(candidate, field, getattr(saved, field))
            return True

        @contextmanager
        def period_owner() -> Iterator[None]:
            # Flush first. Serialize only the final commit with retirement.
            with loop._period_commit_lock:
                if pending is None or not pending.current(loop._period_cancelled):
                    raise StaleGameState("retired_period_summary")
                yield

        try:
            if not get_game_db().save_game_progress(
                game_id, candidate, snapshot_guard=guard,
                commit_guard=period_owner() if pending is not None else None,
            ):
                return False
        except StaleGameState:
            return False
        if period_only:
            # Do not transplant a new chapter into a stale worker's live session.
            return True
        # Deserialization drops derived values such as game_over=False.
        # Save the database's canonical date, but leave the live calendar
        # untouched: changing its shape aborts an in-flight daily generation.
        for field in type(candidate).model_fields:
            if field != "timeline":
                setattr(state, field, getattr(candidate, field))
        return True


def bind_daily_worker(loop: GameLoop, game_id: int) -> None:
    loop._daily_postprocess_persist_callback = partial(save_daily_enrichment, loop, game_id)


def _mark_orphaned_generation_interrupted(game_loop: Any) -> None:
    """A persisted running marker without an attachable worker is retryable."""
    player_state = game_loop.get_state()
    marker = getattr(player_state, "resume_view", None)
    if not isinstance(marker, dict) or marker.get("phase") != "generating":
        return
    player_state.resume_view = {
        **marker,
        "phase": "failed",
        "error": "上次生成会话已中断，请点击恢复当前进度后重试。",
    }


def recover_interrupted_generation(loop: GameLoop, game_id: int, *, session: Any = None) -> None:
    marker = getattr(loop.player_state, "resume_view", None)
    if not isinstance(marker, dict) or marker.get("phase") != "generating":
        return
    try:
        transaction = GenerationSnapshot.start(loop, game_id, session)
        _mark_orphaned_generation_interrupted(transaction.draft)
        state = transaction.draft.player_state
        if state is None or not transaction.save(state):
            raise HTTPException(status_code=503, detail="Could not persist interrupted generation")
    except EventGenerationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
