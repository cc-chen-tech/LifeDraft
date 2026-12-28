"""Question-specific, read-only view of settled chapters and decisions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Mapping, Optional

from src.game.continuity_ledger import _story_hash
from src.game.daily_timeline import build_daily_timeline
from src.utils.financial_narrative import (
    contains_authoritative_financial_state,
    sanitize_authoritative_financial_clauses,
)

# Keep room for identities and current relationships, even in a 672-day save.
MAX_EVENTS = 32
MAX_EXCERPTS = 6
EXCERPT_CHARS = 1800


@dataclass
class Chapter:
    event_id: str
    summary: str
    choice: str
    date_info: dict[str, Any]
    week: Optional[int] = None
    turn: Optional[int] = None
    story: str = ""
    decision: dict[str, Any] = field(default_factory=dict)


@dataclass
class History:
    current: dict[str, Any] = field(default_factory=dict)
    dates: dict[str, str] = field(default_factory=dict)
    target_events: Optional[set[str]] = None
    events: list[Chapter] = field(default_factory=list)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _calendar(timeline: Any) -> dict[str, Any]:
    if not isinstance(timeline, Mapping) or timeline.get("version") != 2:
        return {}
    try:
        return build_daily_timeline(
            start_date=timeline["start_date"], day_index=timeline["day_index"]
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}


def _decision(day: Mapping[str, Any]) -> dict[str, Any]:
    # Only expose the chosen option and applied changes, never the option list,
    # speculative effects, prefetched text or generated postprocessing.
    # Even a choice whose entire text was removed by the financial filter
    # still represents one real settlement.
    fields: dict[str, Any] = {"choice_recorded": True}
    selected = day.get("choice_option_index")
    if type(selected) is int and selected >= 0:
        fields["option_number"] = selected + 1
    recommended = day.get("recommendation_selected")
    if isinstance(recommended, bool):
        fields["recommendation_selected"] = recommended
    effects = day.get("effects_applied")
    changes = effects.get("relationships") if isinstance(effects, Mapping) else None
    if isinstance(changes, Mapping):
        fields["relationship_changes"] = {
            name: delta
            for name, delta in changes.items()
            if isinstance(name, str)
            and type(delta) is int
            and not contains_authoritative_financial_state(name)
        }
    return fields


def _attach_days(
    chapters: dict[str, Chapter],
    ledger: dict[str, Mapping[str, Any]],
    days: Any,
    clock: dict[str, Any],
) -> None:
    if not clock or not isinstance(days, list):
        return
    start = date.fromisoformat(clock["start_date"])
    by_index = {
        item.date_info["day_index"]: item.event_id
        for item in chapters.values()
        if type(item.date_info.get("day_index")) is int
    }
    first_retained = min(by_index, default=clock["completed_days"])
    for day in days:
        if not isinstance(day, Mapping) or day.get("status", "committed") != "committed":
            continue
        index = day.get("day_index")
        if type(index) is not int or not 0 <= index < clock["completed_days"]:
            continue
        story_date = (start + timedelta(days=index)).isoformat()
        if day.get("story_date") != story_date:
            continue
        event_id = _text(day.get("event_id"))
        if "legacy_week" in day and "legacy_round" in day:
            event_id = f"w{day['legacy_week']}-r{day['legacy_round']}"
        choice = _text(day.get("choice"))
        if not event_id or not choice or by_index.get(index, event_id) != event_id:
            continue
        story = day.get("event_description")
        if not isinstance(story, str):
            continue
        entry = ledger.get(event_id)
        if entry is not None:
            chapter = chapters.get(event_id)
            if not chapter or chapter.date_info.get("day_index", index) != index:
                continue
            if chapter.date_info.get("story_date", story_date) != story_date:
                continue
            if entry.get("story_hash") and entry["story_hash"] != _story_hash(story):
                continue
            if chapter.choice != sanitize_authoritative_financial_clauses(choice):
                continue
        else:
            # The ledger rolls off after 600 entries. Earlier settled days on
            # this branch still hold the original choice and the story itself.
            if index >= first_retained or event_id in chapters:
                continue
            chapter = Chapter(event_id, "", choice, {})
            chapters[event_id] = chapter
        chapter.date_info = {"story_date": story_date, "day_number": index + 1}
        chapter.story = story
        chapter.decision = _decision(day)
        by_index[index] = event_id


def _terms(text: str) -> set[str]:
    words = set(re.findall(r"[a-z]{3,}", text.lower()))
    for part in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(part[i : i + 2] for i in range(len(part) - 1))
    return words


_NUM_CHARS = r"零〇一二两三四五六七八九十百\d"
_NUM = rf"[{_NUM_CHARS}]{{1,5}}"
_DATE = re.compile(rf"(?<!\d)(?:({_NUM})\s*[年/-]\s*)?({_NUM})\s*[月/-]\s*({_NUM})\s*[日号]?")
_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")


def story_number(label: str) -> int:
    digits = label.translate(_DIGITS)
    if digits.isdecimal():
        return int(digits)
    match = re.fullmatch(r"(?:(\d)百)?0?(?:(\d?)十)?(\d)?", digits)
    if not match:
        return -1
    h, t, u = match.groups()
    return int(h or 0) * 100 + int(1 if t == "" else t or 0) * 10 + int(u or 0)


def _date_parts(match: re.Match[str]) -> tuple[int, int, int]:
    year, month, day = match.groups()
    return story_number(year or "0"), story_number(month), story_number(day)


def is_calendar_answer(reply: str) -> bool:
    """A date-only answer need not share two consecutive words with a calendar."""
    text = reply.strip(" \n。.！!")
    return bool(_DATE.fullmatch(text) or re.fullmatch(rf"(?:公元)?{_NUM}\s*[年月日号]", text))


def unsupported_values(reply: str, support: str) -> list[str]:
    # Only strip consecutive list markers at the beginning of lines. Numbers
    # inside an item, including decimal quantities, still need evidence.
    marker = re.compile(r"(?m)^[ \t]*(\d{1,3})(?:[.)）][ \t]+|、[ \t]*)")
    labels = marker.findall(reply)
    if len(labels) > 1 and labels == [str(i + 1) for i in range(len(labels))]:
        reply = marker.sub("", reply)

    # A date is a unit. Do not construct a new date from independent numbers
    # such as an option number and the year and month of a different event.
    dates = {_date_parts(m) for m in _DATE.finditer(support)}
    for match in _DATE.finditer(reply):
        year, month, day = _date_parts(match)
        if not any((not year or y == year) and (m, d) == (month, day) for y, m, d in dates):
            return [match[0].strip()]

    # Match stand-alone components by unit. The 08 in 0690-08-14
    # supports "8月", not "8号", "8年", or "8封信".
    # 前一日 is relative, not the first of the month. Nor is the tail
    # of 第十一日 a standalone 一日; the full ordinal is checked below.
    relative_day = re.compile(r"([前后上下同])[一1]日")
    reply = relative_day.sub(r"\1日", reply)
    support = relative_day.sub(r"\1日", support)
    component = re.compile(rf"(?<![第{_NUM_CHARS}])({_NUM})\s*([年月日号])")
    if dates:
        components = {(idx, n) for d in dates for idx, n in enumerate(d) if n}
        units = {"年": 0, "月": 1, "日": 2, "号": 2}
        components.update(
            (units[unit], story_number(n)) for n, unit in component.findall(_DATE.sub("", support))
        )
        reply = _DATE.sub("", reply)
        for match in component.finditer(reply):
            if (units[match[2]], story_number(match[1])) not in components:
                return [match[0]]
        reply = component.sub("", reply)

    def values(text: str) -> set[str]:
        text = _DATE.sub("", text)
        text = re.sub(
            rf"({_NUM})(?=年|月|日|周|岁|元|%|％)",
            lambda m: str(story_number(m[1])),
            text,
        )
        return set(re.findall(r"\d+(?:\.\d+)?", text))

    relative_years = re.compile(r"前年|去年|明年|后年")
    return sorted(
        (values(reply) - values(support))
        | (set(relative_years.findall(reply)) - set(relative_years.findall(support)))
    )


def _target_days(question: str, clock: dict[str, Any]) -> set[int]:
    if not clock:
        return set()
    targets = {story_number(n) for n in re.findall(rf"第\s*({_NUM})\s*[天日章]", question)}
    targets.update(int(n) for n in re.findall(r"\bday\s+(\d{1,3})\b", question, re.I))
    if re.search(r"开局|一开始|最初|first day", question, re.I):
        targets.add(1)
    if re.search(r"昨天|昨日|上一次|上次|上一章|上回|yesterday", question, re.I):
        targets.add(clock["completed_days"])
    if re.search(r"前天|前日", question):
        targets.add(clock["completed_days"] - 1)
    start = date.fromisoformat(clock["start_date"])
    for match in _DATE.finditer(question):
        year, month, day = _date_parts(match)
        for y in range(start.year, date.fromisoformat(clock["current_date"]).year + 1):
            try:
                if not year or year == y:
                    targets.add((date(y, month, day) - start).days + 1)
            except ValueError:
                continue
    return targets


def _excerpt(story: str, terms: set[str]) -> str:
    if len(story) <= EXCERPT_CHARS:
        return story
    passages = list(re.finditer(r"[^。！？!?\n]+[。！？!?]?", story))
    if not passages:
        return ""
    best = max(passages, key=lambda m: len(_terms(m[0]) & terms))
    start = max(0, min(best.start() - EXCERPT_CHARS // 3, len(story) - EXCERPT_CHARS))
    return (
        ("…" if start else "")
        + story[start : start + EXCERPT_CHARS]
        + ("…" if start + EXCERPT_CHARS < len(story) else "")
    )


def history_for_question(timeline: Any, days: Any, entries: Any, question: str) -> History:
    """Join a ledger entry only to its own settled original, then rank before capping."""
    clock = _calendar(timeline)
    ledger = (
        {
            _text(row.get("event_id")): row
            for row in entries
            if isinstance(row, Mapping) and _text(row.get("event_id"))
        }
        if isinstance(entries, (list, tuple))
        else {}
    )
    chapters: dict[str, Chapter] = {}
    for key, row in ledger.items():
        if row.get("status") != "committed":
            continue
        info = row.get("date_info")
        info = dict(info) if isinstance(info, Mapping) else {}
        if clock and type(info.get("day_index")) is int:
            if not 0 <= info["day_index"] < clock["completed_days"]:
                continue
            info["day_number"] = info["day_index"] + 1
        if "day_number" not in info:
            for key_name, label in (("week", "week_number"), ("round", "round_number")):
                if type(row.get(key_name)) is int and row[key_name] >= 0:
                    info[label] = row[key_name] + 1
        chapters[key] = Chapter(
            key,
            _text(row.get("summary")),
            _text(row.get("choice")),
            info,
            row.get("week"),
            row.get("round"),
        )
    _attach_days(chapters, ledger, days, clock)
    history = History()
    if clock:
        history.current = {
            "story_date": clock["current_date"],
            "day_number": clock["day_number"],
            "week_number": clock["week_number"],
            "completed_days": clock["completed_days"],
            "choice_count": sum(bool(ch.choice or ch.decision) for ch in chapters.values()),
        }
        flags = [
            ch.decision["recommendation_selected"]
            for ch in chapters.values()
            if "recommendation_selected" in ch.decision
        ]
        if flags:
            history.current["recommendation_taken_count"] = flags.count(True)
            history.current["recommendation_skipped_count"] = flags.count(False)
    terms = _terms(question)
    targets = _target_days(question, clock)
    weeks = {story_number(n) for n in re.findall(rf"第\s*({_NUM})\s*周", question)}
    weeks.update(int(n) for n in re.findall(r"\bweek\s+(\d{1,3})\b", question, re.I))
    rounds = {story_number(n) for n in re.findall(rf"第\s*({_NUM})\s*(?:回合|轮)", question)}
    rounds.update(int(n) for n in re.findall(r"\bround\s+(\d{1,3})\b", question, re.I))
    if weeks and targets and not rounds and clock and re.search(r"周\s*第", question):
        rounds, targets = targets, set()
    # The outcome of a choice is often narrated in the next chapter. Rank
    # that scene too, but never let it authorize a choice for the earlier day.
    follow_up = None
    if len(targets) == 1 and re.search(
        r"接下来|后来|随后|之后|结果|次日|当天|哪天|什么时候|what happened next|afterward",
        question,
        re.I,
    ):
        follow_up = next(iter(targets)) + 1
    if targets or weeks or rounds:
        history.target_events = set()
    ordered = sorted(
        chapters.values(),
        key=lambda c: (
            c.date_info["day_number"] if type(c.date_info.get("day_number")) is int else 0
        ),
    )
    scores = {}
    skipped = bool(re.search(r"(?:没|未|不|放弃|拒绝).{0,5}推荐", question))
    first = bool(re.search(r"第一次|首次|最早|first time", question, re.I))
    for index, ch in enumerate(ordered):
        when = _text(ch.date_info.get("story_date"))
        if when:
            history.dates[ch.event_id] = when
        number = ch.date_info.get("day_number")
        if type(number) is int:
            week, turn = divmod(number - 1, 7)
            week, turn = week + 1, turn + 1
        else:
            week, turn = ch.date_info.get("week_number", 0), ch.date_info.get("round_number", 0)
        hit = (type(number) is int and number in targets) or (
            bool(weeks or rounds)
            and (not weeks or week in weeks)
            and (not rounds or turn in rounds)
        )
        if hit and history.target_events is not None:
            history.target_events.add(ch.event_id)
        text = ((ch.story or ch.summary) + "\n" + ch.choice).lower()
        scores[ch.event_id] = (
            hit,
            type(number) is int and number == follow_up,
            skipped and ch.decision.get("recommendation_selected") is False,
            -index if first and skipped else 0,
            len(_terms(text) & terms) if len(terms) > 64 else sum(term in text for term in terms),
            index,
        )

    ranked = sorted(ordered, key=lambda c: scores[c.event_id], reverse=True)
    # Keep the latest decisions even if the user's wording matches an older scene.
    keep = {ch.event_id for ch in (ranked[: MAX_EVENTS - 7] + ordered[-7:])}
    excerpts = {ch.event_id for ch in ranked[:MAX_EXCERPTS]}
    for ch in ordered:
        if ch.event_id not in keep:
            continue
        if ch.event_id in excerpts and ch.story:
            ch.summary = _excerpt(sanitize_authoritative_financial_clauses(ch.story), terms)
        elif contains_authoritative_financial_state(ch.summary):
            ch.summary = ""
        if ch.choice and not contains_authoritative_financial_state(ch.choice):
            ch.decision["player_choice"] = ch.choice
        history.events.append(ch)
    return history
