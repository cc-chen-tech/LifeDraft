"""Publish weekly background results only after their settlement has committed."""

from __future__ import annotations

import logging
from copy import deepcopy

from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import GenerationSnapshot, _attached
from src.game.daily_timeline import is_daily_timeline
from src.game.state import PlayerState

logger = logging.getLogger(__name__)

_COLLECTIONS = ("items", "landmarks")
_PERIODS = ("four_week_summaries", "yearly_summaries")


def _owns_history(tx: GenerationSnapshot, owner: PlayerState) -> bool:
    source = tx.source
    return (
        _attached(tx.loop, tx.session)
        and tx.loop.player_state is owner
        and not is_daily_timeline(owner)
        and owner.save_branch == source.save_branch
        and owner.week >= source.week
        and owner.round_history[:len(source.round_history)] == source.round_history
        and owner.weekly_summaries[:len(source.weekly_summaries)] == source.weekly_summaries
    )


def _merge_results(before: PlayerState, worker: PlayerState, target: PlayerState) -> bool:
    """Keep later edits to an individual item, landmark, profile or summary."""
    changed = False
    for field in _COLLECTIONS:
        old = getattr(before, field)
        current = getattr(target, field)
        for key, value in getattr(worker, field).items():
            if key in target.collection_exclusions.get(field, []):
                continue
            if old.get(key) != value and current.get(key) == old.get(key):
                current[key] = value
                changed = True
    profiles = "character_profiles"
    old_profiles = before.world_model_data.get(profiles, {})
    new_profiles = worker.world_model_data.get(profiles, {})
    if old_profiles != new_profiles and target.world_model_data.get(profiles, {}) == old_profiles:
        target.world_model_data[profiles] = new_profiles
        changed = True
    for field in _PERIODS:
        prior = getattr(before, field)
        updated = getattr(worker, field)
        if prior != updated and getattr(target, field) == prior:
            setattr(target, field, updated)
            changed = True
    return changed


def _enrich(tx: GenerationSnapshot, owner: PlayerState) -> None:
    try:
        with tx.loop._daily_mutation_lock:
            if not _owns_history(tx, owner):
                return
            # Earlier weeks on this queue may have finished since this choice
            # committed. Keep the settled story window, refresh only their outputs.
            before = tx.source
            for field in (*_COLLECTIONS, *_PERIODS):
                setattr(before, field, deepcopy(getattr(owner, field)))
            before.world_model_data["character_profiles"] = deepcopy(
                owner.world_model_data.get("character_profiles", {})
            )
            worker = before.model_copy(deep=True)
            tx.draft.player_state = worker

        tx.draft._finalizer._run_post_week_enrichment_tasks(before.week)

        with tx.loop._daily_mutation_lock:
            if not _owns_history(tx, owner):
                return
            current = GenerationSnapshot.start(tx.loop, tx.game_id, tx.session)
            target = current.draft.player_state
            if target is not None and _merge_results(before, worker, target):
                if not current.save(target):
                    logger.warning("Weekly enrichment could not be saved")
    except EventGenerationConflict:
        return
    except Exception as exc:
        logger.warning("Weekly enrichment failed (%s)", type(exc).__name__)


def queue_weekly_enrichment(tx: GenerationSnapshot) -> None:
    """Reuse the game's serial postprocessing queue, outside the foreground action."""
    owner = tx.loop.player_state
    if owner is None:
        return
    try:
        tx.loop._daily_postprocessor.submit(_enrich, tx, owner)
    except RuntimeError:
        # Session shutdown cannot invalidate an already committed choice.
        logger.info("Skipped weekly enrichment on closing session")
