"""Adapt settled chapters to the final review without modifying a playable save."""

from typing import Any

from src.game.daily_timeline import is_daily_timeline, legacy_position_day_index
from src.game.period_summaries import summary_text
from src.game.state import PlayerState
from src.services.life_history import completed_days, life_history
from src.services.life_summary_parts import Evidence, chapter, pack
from src.utils.financial_narrative import sanitize_authoritative_financial_clauses

Record = dict[str, Any]


def review_state(player: PlayerState) -> PlayerState:
    """Use display weeks on a private projection, not the legacy game clock."""
    if not is_daily_timeline(player) and not isinstance(getattr(player, "day_history", None), list):
        return player
    days = completed_days(player)
    if not days and not is_daily_timeline(player):
        return player
    by_day = {day["day_index"]: day for day in days}
    rounds, choices = [], []
    completed = int((player.timeline or {}).get("day_index", 0))
    for item in life_history(player):
        index = item.get("day_index")
        if index is None:
            index = legacy_position_day_index(item["week"], item["round"])
        day = by_day.get(index, {})
        completed = max(completed, index + 1)
        week = index // 7 + 1
        choice = item.get("choice_text")
        if choice:
            choices.append({
                "week": week, "choice": choice,
                "choice_option_index": day.get("choice_option_index"),
            })
        raw = day.get("effects_applied", day.get("effects"))
        effects = {
            key: raw[key] for key in ("energy", "knowledge", "mood")
            if isinstance(raw, dict) and type(raw.get(key)) is int
        }
        description = summary_text(day) or item["story_text"] or choice or ""
        rounds.append({
            "week": week, "day_index": index, "effects": effects,
            "weekly_decay": bool(day) and "legacy_week" not in day and (index + 1) % 7 == 0,
            "summary": sanitize_authoritative_financial_clauses(description),
        })
    return player.model_copy(update={
        "week": (completed + 6) // 7, "decision_history": choices, "round_history": rounds,
    })


def ending_parts(player: PlayerState) -> list[Evidence]:
    history = life_history(player)
    inputs = [chapter(row) for row in history]
    # Some early saves have only a choice log, plus an archive of period
    # summaries. Use it when no original chapter text survived.
    if not any(row.get("story_text") for row in history):
        for entries in (player.four_week_summaries, player.yearly_summaries):
            periods = [text for entry in entries if (text := summary_text(entry))]
            if periods:
                inputs.extend(Evidence(1, max(player.week, 1), text) for text in periods)
                break
    return pack(inputs)


def daily_curves(player: PlayerState) -> dict[str, list[int]]:
    """Undo applied (already clamped) deltas from the observed final stats."""
    values = {key: int(getattr(player, key)) for key in ("energy", "mood", "knowledge")}
    curves = {key: [value] for key, value in values.items()}
    by_week: dict[int, list[Record]] = {}
    for record in player.round_history:
        by_week.setdefault(record["week"], []).append(record)
    for week in range(player.week, 0, -1):
        for record in reversed(by_week.get(week, [])):
            if record["weekly_decay"]:
                values["mood"] = min(100, values["mood"] + 2)
            for key, delta in record["effects"].items():
                values[key] = max(0, min(100, values[key] - delta))
        for key, value in values.items():
            curves[key].append(value)
    return {key: points[::-1] for key, points in curves.items()}
