"""Adapt settled chapters to the final review without modifying a playable save."""

from typing import Any, NamedTuple

from config.settings import settings
from src.game.daily_timeline import is_daily_timeline, legacy_position_day_index
from src.game.effects import normalize_resource_effects
from src.game.period_summaries import summary_text
from src.game.state import PlayerState
from src.services.life_history import life_history
from src.services.life_summary_parts import Evidence, chapter, pack
from src.utils.financial_narrative import sanitize_authoritative_financial_clauses

Record = dict[str, Any]


def review_history(player: PlayerState) -> list[Record]:
    """Keep legacy summaries only when no original survived in any mirror."""
    records = []
    for row in life_history(player, for_review=True):
        legacy = row.pop("legacy_summary", None)
        if not row["story_text"] and legacy:
            row["story_text"] = summary_text({"summary": legacy})
        if row["story_text"] or row.get("choice_text"):
            records.append(row)
    return records


def review_days(player: PlayerState) -> int:
    if not is_daily_timeline(player) and not player.day_history:
        return player.week * 7
    elapsed = int((player.timeline or {}).get("day_index", 0))
    return max(elapsed, max((
        day["day_index"] + 1 for day in player.day_history
        if isinstance(day, dict) and type(day.get("day_index")) is int
    ), default=0))


def review_state(player: PlayerState) -> PlayerState:
    """Use display weeks on a private projection, not the legacy game clock."""
    rounds, choices = [], []
    completed = review_days(player)
    for item in review_history(player):
        index = item.get("day_index")
        if index is None:
            index = legacy_position_day_index(item["week"], item["round"])
        completed = max(completed, index + 1)
        week = index // 7 + 1
        choice = item.get("choice_text")
        if choice:
            choices.append({
                "week": week, "choice": choice,
                "choice_option_index": item.get("choice_option_index"),
            })
        description = item["story_text"] or choice or ""
        rounds.append({
            "week": week, "day_index": index, "effects": item.get("effects", {}),
            "weekly_decay": "day_index" in item and not item.get("legacy") and (index + 1) % 7 == 0,
            "summary": sanitize_authoritative_financial_clauses(description),
        })
    return player.model_copy(update={
        "week": (completed + 6) // 7, "decision_history": choices, "round_history": rounds,
    })


def weekly_rewards(player: PlayerState) -> dict[int, dict[str, int]]:
    """Only RoundFinalizer awards the stored bonus, before end-of-week decay."""
    first_native = min((
        entry["day_index"] // 7 for entry in player.day_history
        if isinstance(entry, dict) and type(entry.get("day_index")) is int
        and "legacy_week" not in entry and "legacy_event_description" not in entry
    ), default=None)
    return {
        entry["week"] + 1: normalize_resource_effects(entry.get("bonus_effects"))
        for entry in player.weekly_summaries
        if isinstance(entry, dict) and type(entry.get("week")) is int
        and entry["week"] >= 0 and (first_native is None or entry["week"] < first_native)
    }


def archived_text(player: PlayerState, history: list[Record]) -> list[str]:
    """Without chapter prose use the most detailed surviving archive once."""
    if any(row.get("story_text") for row in history):
        return []
    for entries in (player.weekly_summaries, player.four_week_summaries, player.yearly_summaries):
        periods = [text for entry in entries if (text := summary_text(entry))]
        if periods:
            return periods
    return []


def ending_parts(player: PlayerState) -> list[Evidence]:
    history = review_history(player)
    inputs = [chapter(row) for row in history]
    weeks = max(1, (review_days(player) + 6) // 7)
    inputs.extend(Evidence(1, weeks, text) for text in archived_text(player, history))
    return pack(inputs)


class ResourceHistory(NamedTuple):
    curves: dict[str, list[int]]
    minimum_energy: int


def resource_history(player: PlayerState) -> ResourceHistory:
    """Replay settled changes in order. Clamped weekly decay cannot be undone."""
    # Direct achievement and review callers can also supply an unprojected save.
    if (
        (player.round_history and "weekly_decay" not in player.round_history[0])
        or (not player.round_history and player.day_history)
    ):
        player = review_state(player)
    values = {
        "energy": settings.INITIAL_ENERGY, "mood": settings.INITIAL_MOOD,
        "knowledge": settings.INITIAL_KNOWLEDGE,
    }
    curves = {key: [value] for key, value in values.items()}
    minimum = values["energy"]
    by_week: dict[int, list[Record]] = {}
    rewards = weekly_rewards(player)
    for record in player.round_history:
        by_week.setdefault(record["week"], []).append(record)
    for week in range(1, player.week + 1):
        records = by_week.get(week, [])
        for record in records:
            for key, delta in record["effects"].items():
                values[key] = max(0, min(100, values[key] + delta))
            # An intra-week dip may be gone by the end-of-week chart sample.
            minimum = min(minimum, values["energy"])
        for key, delta in rewards.get(week, {}).items():
            values[key] = max(0, min(100, values[key] + delta))
        minimum = min(minimum, values["energy"])
        if week in rewards or any(record["weekly_decay"] for record in records):
            values["mood"] = max(0, values["mood"] - 2)
        for key, value in values.items():
            curves[key].append(value)
    # Some old saves omit changes. The saved endpoint remains authoritative.
    for key, points in curves.items():
        points[-1] = int(getattr(player, key))
    return ResourceHistory(curves, minimum)
