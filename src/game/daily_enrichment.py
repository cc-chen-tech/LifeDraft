"""Apply a single day's derived story data without rewinding later days."""

import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from typing import Any, Optional

from src.ai.professional_risk import is_display_correction
from src.ai.summary_quality import usable_summary
from src.ai.daily_scene import assign_consequence_ids
from src.game.daily_timeline import legacy_position_day_index
from src.game.narrative_manager import NarrativeManager
from src.game.period_summaries import stored_period
from src.game.state import PlayerState
from src.game.world_model_updater import WorldModelUpdater
from src.services.entity_recognition_materializer import materialize_recognized_entities
from src.services.life_history import completed_days, life_history


# Bump when the final acceptance policy changes, so a corrected policy can recover old windows.
_FOUR_WEEK_POLICY = 1


def four_week_key(state: PlayerState, language: str, end: int, source: tuple[Any, ...]) -> Optional[str]:
    window = (_FOUR_WEEK_POLICY, language, state.save_branch or "original", end, source)
    try:
        raw = json.dumps(window, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        # An older non-canonical input must never block summary generation.
        return None
    return hashlib.sha256(raw.encode()).hexdigest()


def four_week_declines(state: PlayerState, end: int, key: str) -> list[str]:
    saved = state.four_week_rejections.get(str(end))
    if not isinstance(saved, dict) or saved.get("source") != key:
        return []
    attempts = saved.get("attempts")
    if not isinstance(attempts, list) or len(attempts) > 2 or not all(
        isinstance(tag, str) and len(tag) == 32 and not set(tag).difference("0123456789abcdef")
        for tag in attempts
    ):
        return []
    return list(dict.fromkeys(attempts))


def merge_four_week_declines(state: PlayerState, end: int, key: str, attempts: list[str]) -> None:
    """Count distinct rejected drafts, even if two workers started with the same state."""
    if attempts:
        prior = four_week_declines(state, end, key)
        state.four_week_rejections[str(end)] = {
            "source": key, "attempts": list(dict.fromkeys(prior + attempts))[:2],
        }


def settled_record_identity(record: dict[str, Any]) -> tuple[Any, ...]:
    """Allow summary and entity enrichment without crossing a different story branch."""
    return tuple(record.get(key) for key in (
        "event_id", "revision", "week", "round", "day_index", "story_date",
        "event_description", "story_continuation", "choice", "choice_option_index",
        "option_index", "selected_option_index", "options", "effects_applied", "effects",
        "is_custom", "legacy_event_description", "legacy_story_continuation",
    ))


def summary_window(
    state: PlayerState, start: int, end: int, yearly: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    days = [row for row in completed_days(state) if start <= row["day_index"] <= end]
    if state.story_history or state.round_history or state.decision_history:
        # V1 migration projects only round_history. Reuse the same authoritative
        # merge as the manual review, retaining effects and extraction receipts.
        # Older saves may omit round numbers. Several separate rounds then
        # share a projected date, so match their occurrences in stored order.
        by_day: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for row in days:
            by_day[row["day_index"]].append(row)
        seen: dict[int, int] = defaultdict(int)
        for entry in life_history(state, keep_positions=True):
            index = entry.get("day_index")
            if index is None:
                index = legacy_position_day_index(entry["week"], entry["round"])
            if not start <= index <= end:
                continue
            same_day = by_day[index]
            position = seen[index]
            seen[index] += 1
            if position == len(same_day):
                same_day.append({})
            original = same_day[position]
            if original and "legacy_week" not in original and "legacy_event_description" not in original:
                continue
            same_day[position] = {
                **original,
                "day_index": index,
                "event_description": entry["story_text"],
                "summary": entry.get("legacy_summary", ""),
                "story_continuation": "",
                "choice": entry.get("choice_text", ""),
                "is_custom": original.get("is_custom", entry.get("is_custom", False)),
                "transition_text": entry.get("transition_text", ""),
            }
        days = [row for index in sorted(by_day) for row in by_day[index]]
    periods: list[dict[str, Any]] = []
    if yearly:
        ends = sorted({
            row["end_day"] for row in state.four_week_summaries
            if isinstance(row, dict) and type(row.get("end_day")) is int
            and start + 27 <= row["end_day"] <= end
        })
        for last in ends:
            if periods and last - 27 <= periods[-1]["end_day"]:
                continue
            period = stored_period(state.four_week_summaries, last, False)
            if period:
                periods.append({**period, "start_day": last - 27})
    return days, periods


def daily_decision(day: dict[str, Any]) -> tuple[str, str]:
    """Explicitly cleared current fields supersede older aliases."""
    choice = day.get("choice", day.get("choice_text", ""))
    continuation = day.get("story_continuation", day.get("continuation", ""))
    return (
        choice if isinstance(choice, str) else "",
        continuation if isinstance(continuation, str) else "",
    )


def daily_prose(day: dict[str, Any], *, allow_summary: bool = True) -> str:
    original = str(day.get("event_description") or "")
    if "event_description" not in day:
        original = "\n\n".join(str(day[key]) for key in (
            "legacy_event_description", "legacy_story_continuation",
        ) if day.get(key))
    if (allow_summary and not original.strip() and usable_summary(day.get("summary"))
            and not is_display_correction(day.get("summary"))):
        original = day["summary"]
    return "\n".join(filter(None, (original, daily_decision(day)[1])))


def summary_source(
    days: list[dict[str, Any]], periods: list[dict[str, Any]], yearly: bool,
) -> tuple[Any, ...]:
    """Only settled branches and the summary inputs in this window are relevant."""
    covered = {
        index for row in periods for index in range(row["start_day"], row["end_day"] + 1)
    } if yearly else set()
    return (
        [(settled_record_identity(row), row.get("transition_text"), daily_decision(row),
          (daily_prose(row), daily_prose(row, allow_summary=False)) if row["day_index"] not in covered else "") for row in days],
        [(row["start_day"], row["end_day"], row["summary"]) for row in periods],
    )


# The aggregate state has no per-entry event IDs. Use recorded patches to
# protect changes made after a delayed day, including removals and resolutions.
def _supersedes(category: str, old: dict[str, Any], newer: dict[str, Any]) -> bool:
    def matches(field: str, *, partial: bool = False) -> bool:
        left = str(old.get(field) or "").strip().casefold()
        right = str(newer.get(field) or "").strip().casefold()
        if not left or not right:
            return False
        return (left in right or right in left) if partial else left == right

    if category == "fact_updates":
        # A new fact replaces only the same category. A removal or an
        # update may act on the whole subject in NarrativeManager.
        return matches("subject") and (
            old.get("action") != "new"
            or newer.get("action") != "new"
            or old.get("category", "situation") == newer.get("category", "situation")
        )
    if category == "habit_updates":
        return matches("character") and matches("habit", partial=True)
    if category == "commitment_updates":
        return matches(
            "description", partial=newer.get("action") in ("fulfilled", "broken", "expired")
        )
    if category == "causal_updates":
        return matches("cause", partial=newer.get("action") == "resolved")
    if category == "foreshadowing_seeds":
        return matches("description")
    return matches("character")


def _current_updates(state: PlayerState, day_index: int, world: dict[str, Any]) -> dict[str, Any]:
    later = []
    for day in state.day_history:
        if not isinstance(day, dict) or not isinstance(day.get("day_index"), int):
            continue
        if day["day_index"] <= day_index:
            continue
        result = day.get("postprocessing")
        if isinstance(result, dict) and isinstance(result.get("world"), dict):
            later.append(result["world"])
    if not later:
        return world

    current = dict(world)
    for category, updates in world.items():
        if not updates:
            continue
        subsequent = [
            item
            for patch in later
            if isinstance(patch.get(category), list)
            for item in patch[category]
            if isinstance(item, dict)
        ]
        current[category] = [
            update
            for update in updates
            if not any(_supersedes(category, update, item) for item in subsequent)
        ]
    return current


def apply_daily_enrichment(
    state: PlayerState,
    record: dict[str, Any],
    narrative: dict[str, Any],
    world: dict[str, Any],
    entities: dict[str, Any],
) -> None:
    """Stage only the affected fields while the daily mutation lock is held."""
    fields = (
        "pending_storylines",
        "established_facts",
        "foreshadowing_seeds",
        "foreshadowing_metrics",
        "character_habits",
        "world_model_data",
        "items",
        "landmarks",
        "characters",
        "relationships",
    )
    staged = state.model_copy(update={key: deepcopy(getattr(state, key)) for key in fields})
    day = record.get("day_index", 0)
    patch = _current_updates(state, day, world)
    NarrativeManager.process_storyline_updates(
        staged, narrative.get("storyline_updates", []), day_index=day
    )
    NarrativeManager.process_fact_updates(staged, patch.get("fact_updates", []))
    NarrativeManager.process_foreshadowing_seeds(
        staged, patch.get("foreshadowing_seeds", []), day_index=day
    )
    NarrativeManager.process_habit_updates(staged, patch.get("habit_updates", []))
    WorldModelUpdater.process_location_updates(staged, patch.get("location_updates", []))
    WorldModelUpdater.process_career_updates(staged, patch.get("career_updates", []))
    WorldModelUpdater.process_commitment_updates(staged, patch.get("commitment_updates", []))
    WorldModelUpdater.process_causal_updates(staged, patch.get("causal_updates", []))
    added = materialize_recognized_entities(staged, entities, source_event_id=record["event_id"])
    assign_consequence_ids(record, narrative)
    for key in fields:
        setattr(state, key, getattr(staged, key))
    record["summary"] = narrative.get("summary", "")
    record["postprocessing"] = {
        "narrative": narrative,
        "world": world,
        "entities": entities,
        "entities_materialized": added,
    }
