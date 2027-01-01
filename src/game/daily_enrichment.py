"""Apply a single day's derived story data without rewinding later days."""

import hashlib
import json
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date
from typing import Any, Mapping, Optional, Union

from config.feature_flags import get_feature
from src.ai.professional_risk import is_display_correction
from src.ai.summary_quality import usable_summary
from src.ai.daily_scene import assign_consequence_ids
from src.game.daily_timeline import build_daily_timeline, is_daily_timeline, legacy_position_day_index
from src.game.narrative_manager import NarrativeManager
from src.game.period_summaries import stored_period
from src.game.state import PlayerState
from src.game.world_model_updater import WorldModelUpdater
from src.game.world_projection_schema import compute_projection_source_hash
from src.services.entity_recognition_materializer import materialize_recognized_entities
from src.services.life_history import completed_days, is_completed_day, life_history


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


def enrichment_branch(state: Union[PlayerState, dict[str, Any]]) -> Optional[str]:
    """Only an opted-in daily worker pins its inputs to a save branch."""
    if not (get_feature("daily_enrichment_history") and is_daily_timeline(state)):
        return None
    branch = state.get("save_branch") if isinstance(state, dict) else state.save_branch
    return str(branch or "original")


def entity_recognition_source(
    snapshot: PlayerState, current: Optional[PlayerState],
) -> Optional[PlayerState]:
    """The legacy worker reads the active player when recognition actually starts."""
    return snapshot if enrichment_branch(snapshot) is not None else current


def matches_story_date(timeline: Any, row: Mapping[str, Any], index: int) -> bool:
    """Old snapshots may omit dates. An explicit date must agree with the clock."""
    value = row.get("story_date")
    if value is None or value == "":
        return True
    if not isinstance(timeline, dict):
        return False
    try:
        actual = date.fromisoformat(value)
        if timeline.get("start_date"):
            return (actual - date.fromisoformat(timeline["start_date"])).days == index
        current = date.fromisoformat(timeline["current_date"])
        cursor = timeline.get("day_index")
        return type(cursor) is int and (actual - current).days == index - cursor
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def enrichment_days(state: Union[PlayerState, dict[str, Any]]) -> list[dict[str, Any]]:
    """Only the original rows can be used as settlement write targets."""
    history = (state.get("day_history") or []) if isinstance(state, dict) else state.day_history
    branch = enrichment_branch(state)
    if branch is None:
        return history
    days = [
        row
        for row in history
        if isinstance(row, dict)
        and is_completed_day(state, row)
        and (row.get("save_branch", branch) or "original") == branch
    ]
    # Several migrated rounds can legitimately share a calendar slot. Native
    # days have exactly one choice. Never infer a winner from arrival order.
    counts = Counter(row["day_index"] for row in days if "legacy_week" not in row)
    timeline = state.get("timeline") if isinstance(state, dict) else state.timeline
    return [
        row for row in days
        if ("legacy_week" in row or counts[row["day_index"]] == 1)
        and matches_story_date(timeline, row, row["day_index"])
    ]


def _matches_receipt(day: dict[str, Any], applied: Optional[dict[str, Any]]) -> bool:
    """Reject contradictory provenance while accepting old days with no pointers."""
    pointer = day.get("world_projection_identity")
    pointer = pointer if isinstance(pointer, dict) else {}
    sources = [pointer] if applied is None else [applied, pointer]
    if applied is not None and not {
        "event_id", "revision", "day_index", "option_index", "source_hash"
    }.issubset(applied):
        return False

    options = day.get("options")
    digest = None
    for source in sources:
        for key, kind in (("event_id", str), ("revision", int), ("day_index", int)):
            if key not in source:
                continue
            value = source[key]
            if type(value) is not kind or type(day.get(key)) is not kind or value != day[key]:
                return False
            if isinstance(value, str):
                if not value.strip():
                    return False
            elif key == "revision" and value < 1:
                return False
        if "option_index" in source:
            selected = day.get("choice_option_index")
            if not (
                type(selected) is int and isinstance(options, list) and 0 <= selected < len(options)
                and type(source["option_index"]) is int and source["option_index"] == selected
            ):
                return False
        if "source_hash" in source:
            story = day.get("event_description", day.get("story"))
            if not isinstance(story, str) or not isinstance(options, list):
                return False
            if digest is None:
                digest = compute_projection_source_hash(story, options)
            if source["source_hash"] != digest:
                return False
    return True


def _unverified_sources(layer: Any) -> set[tuple[str, Optional[int]]]:
    """Remember the named event even when a bad date or revision drops its receipt."""
    unverified: set[tuple[str, Optional[int]]] = set()
    if not isinstance(layer, dict):
        return unverified
    for field in ("unverified_sources", "applied_sources"):
        entries = layer.get(field)
        if not isinstance(entries, list):
            continue
        for row in entries:
            if not isinstance(row, dict):
                continue
            index = row.get("day_index")
            event, revision = row.get("event_id"), row.get("revision")
            if not isinstance(event, str) or not event.strip():
                continue
            if type(revision) is int and revision > 0:
                if field == "applied_sources" and type(index) is int and index >= 0:
                    continue
                unverified.add((event, revision))
            elif field == "applied_sources":
                unverified.add((event, None))
    return unverified


def preserve_receipt_conflicts(state: PlayerState, original: dict[str, Any]) -> None:
    """Keep only identifiers when loading would turn a bad source into no evidence."""
    layer = state.world_projection_state
    entries = original.get("applied_sources")
    if "unverified_sources" not in layer and (
        not isinstance(entries, list) or len(entries) == len(layer["applied_sources"])
    ):
        return
    unverified = _unverified_sources(original)
    layer.pop("unverified_sources", None)
    if not unverified:
        return
    days = enrichment_days(state)
    _, accepted = receipt_sources(layer, days)
    for day in days:
        event, revision = day.get("event_id"), day.get("revision")
        if not (isinstance(event, str) and type(revision) is int and revision > 0):
            continue
        if day["day_index"] in accepted:
            continue
        if (event, revision) in unverified or (event, None) in unverified:
            layer.setdefault("unverified_sources", []).append(
                {"event_id": event, "revision": revision}
            )


def receipt_sources(
    layer: Any, days: list[dict[str, Any]],
) -> tuple[set[int], dict[int, dict[str, Any]]]:
    """Return rejected row positions and verified projection origins by day."""
    ledger: dict[int, list[dict[str, Any]]] = defaultdict(list)
    event_days: dict[str, set[int]] = defaultdict(set)
    unverified = _unverified_sources(layer)
    entries = layer.get("applied_sources") if isinstance(layer, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            index = entry.get("day_index")
            if type(index) is not int or index < 0:
                continue
            ledger[index].append(entry)
            if isinstance(entry.get("event_id"), str):
                event_days[entry["event_id"]].add(index)
    disputed = set()
    verified = set()
    accepted = {}
    for position, day in enumerate(days):
        index = day["day_index"]
        sources = ledger.get(index, [])
        event = str(day.get("event_id") or "")
        recorded = event_days.get(event)
        revision = day.get("revision")
        conflict = (event, None) in unverified or (
            type(revision) is int and (event, revision) in unverified
        )
        if (
            (recorded and recorded != {index})
            or (not sources and conflict)
            or len(sources) > 1
            or not _matches_receipt(day, sources[0] if sources else None)
        ):
            disputed.add(index)
        elif sources:
            verified.add(position)
            accepted[index] = {key: day[key] for key in ("day_index", "event_id", "revision")}
    # A migrated round can share a date with a native settlement. Only a
    # row that matched the ledger itself can survive a conflict on that date.
    rejected_rows = {
        position for position, day in enumerate(days)
        if day["day_index"] in disputed and position not in verified
    }
    return rejected_rows, accepted


def verified_projection_record(record: Any, accepted: dict[int, dict[str, Any]]) -> bool:
    """Match a materialized fact to a verified settlement, including its revision."""
    origin = record.get("source") if isinstance(record, dict) else None
    return (
        isinstance(origin, dict)
        and type(origin.get("day_index")) is int
        and type(origin.get("revision")) is int
        and accepted.get(origin["day_index"]) == origin
    )


def projection_matches_history(
    layer: Any, accepted: dict[int, dict[str, Any]], cursor: int,
) -> bool:
    """A rewind may truncate the ledger without rolling back the world or its watermarks."""
    if not isinstance(layer, dict):
        return layer is None
    for key in ("applied_through_day_index", "projected_through_day_index"):
        index = layer.get(key, -1)
        if type(index) is not int or not -1 <= index < cursor:
            return False
    entries = layer.get("applied_sources", [])
    if not isinstance(entries, list) or len(entries) != len(accepted):
        return False
    world = layer.get("world", {})
    return isinstance(world, dict) and all(
        isinstance(rows, list) and all(verified_projection_record(row, accepted) for row in rows)
        for rows in world.values()
    )


def _world_changes(world: Any, key: str, *fields: str) -> list[dict[str, Any]]:
    rows = world.get(key) if isinstance(world, dict) else None
    if not isinstance(rows, list):
        return []
    return [
        row
        for row in rows
        if isinstance(row, dict) and all(isinstance(row.get(field, ""), str) for field in fields)
    ]


def applied_receipt(day: dict[str, Any]) -> Optional[dict[str, Any]]:
    receipt = day.get("postprocessing")
    if not isinstance(receipt, dict):
        return None
    # A failed save can leave an already applied patch awaiting confirmation.
    status = day.get("postprocessing_status")
    if status == "complete" or (status == "failed" and "entities_materialized" in receipt):
        return receipt
    return None


def daily_extraction_state(state: PlayerState, record: dict[str, Any]) -> PlayerState:
    """Build the input to extraction without rolling the live aggregates back."""
    if enrichment_branch(state) is None:
        return state
    index = record["day_index"]
    previous = [row for row in enrichment_days(state) if row["day_index"] < index]
    if state.round_history and any("legacy_week" in day for day in previous):
        # Migration can lose a retraction or an alias. Match ordered originals
        # in the review view, without replacing native settlements or write targets.
        restored, _ = summary_window(state, 0, index - 1, False)
        legacy = [day for day in restored if "legacy_week" in day]
        previous = [day for day in previous if "legacy_week" not in day]
        previous.extend(enrichment_days(state.model_copy(update={"day_history": legacy})))
    previous.sort(key=lambda row: row["day_index"])
    # Entity recognition also reads the displayed event and falls back to
    # weekly history. Neither is an authority for a settled daily choice.
    view = state.model_copy(
        update={
            "current_event_data": None,
            "round_history": [],
            "day_history": deepcopy([*previous, record]),
        }
    )
    # Unlike a displayed event, this choice has settled. Its own projection
    # may already be applied when ordinary enrichment starts.
    rejected_rows, accepted = receipt_sources(state.world_projection_state, view.day_history)
    # Keep accepted prose and choices, but not summaries, consequences or entity
    # changes derived from a different draft. Only the detached view is edited.
    for position, day in enumerate(view.day_history[:-1]):
        if position in rejected_rows:
            day.pop("postprocessing", None)
            day.pop("summary", None)
    timeline = state.timeline or {}
    if (
        not rejected_rows and timeline.get("day_index") == index + 1
        and len(view.day_history) == len(state.day_history)
        and projection_matches_history(state.world_projection_state, accepted, index + 1)
        and all(
            isinstance(thread, dict)
            and type(thread.get("last_mentioned_day", -1)) is int
            and thread.get("last_mentioned_day", -1) < index
            for thread in state.pending_storylines
        )
    ):
        # In-order processing preserves the initial v1 baseline, which has no
        # daily receipts. Freeze the inputs before releasing the settlement lock.
        view.pending_storylines = deepcopy(state.pending_storylines)
        view.established_facts = deepcopy(state.established_facts)
        view.character_habits = deepcopy(state.character_habits)
        view.items = state.items.copy()
        view.characters = state.characters.copy()
        view.landmarks = state.landmarks.copy()
        return view

    view.pending_storylines = []
    view.established_facts = []
    view.character_habits = []
    view.items, view.characters, view.landmarks = {}, {}, {}
    for day in view.day_history[:-1]:
        receipt = applied_receipt(day)
        if receipt is None:
            continue
        narrative = receipt.get("narrative")
        updates = narrative.get("storyline_updates", []) if isinstance(narrative, dict) else []
        # Settlement advances the clock before the original extraction runs.
        view.timeline = {"version": 2, "day_index": day["day_index"] + 1}
        NarrativeManager.process_storyline_updates(view, updates, day_index=day["day_index"])
        world = receipt.get("world")
        NarrativeManager.process_fact_updates(
            view, _world_changes(world, "fact_updates", "subject", "fact")
        )
        NarrativeManager.process_habit_updates(
            view,
            _world_changes(
                world,
                "habit_updates",
                "character",
                "habit",
                "old_habit",
                "new_habit",
            ),
        )
        added = receipt.get("entities_materialized")
        if isinstance(added, dict):
            for field in ("items", "characters", "landmarks"):
                names = added.get("added_" + field)
                if isinstance(names, list):
                    current = getattr(state, field)
                    getattr(view, field).update(
                        {
                            name: current[name]
                            for name in names
                            if isinstance(name, str) and name in current
                        }
                    )
    view.timeline = build_daily_timeline(start_date=timeline["start_date"], day_index=index + 1)
    return view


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
    guarded = enrichment_branch(state) is not None
    days = [
        day for day in enrichment_days(state)
        if isinstance(day, dict) and isinstance(day.get("day_index"), int)
        and day["day_index"] > day_index
    ]
    rejected_rows: set[int] = set()
    if guarded and days:
        rejected_rows, _ = receipt_sources(state.world_projection_state, days)
    for position, day in enumerate(days):
        if position in rejected_rows:
            continue
        result = applied_receipt(day) if guarded else day.get("postprocessing")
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
