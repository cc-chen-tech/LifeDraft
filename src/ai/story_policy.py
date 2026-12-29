"""Side-effect free decisions on one candidate and its immutable request boundaries."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache, partial
from typing import Literal, Optional

from src.ai.budgets import ABSOLUTE_MAX_NARRATIVE_CHARS, NarrativeBudget, measure_narrative_length
from src.ai.daily_opening import DAILY_HEADING_PREFIX, DAILY_PARAGRAPH_SEPARATOR, resembles_daily_title
from src.ai.ending_review import needs_ending_review
from src.ai.narrative_body import is_plain_narrative
from src.ai.narrative_evidence import (
    _CLAUSE,
    asserted_clause_matches,
    mask_quoted_passages,
    sentence_evidence,
)
from src.ai.professional_risk import find_unsafe_professional_claims


@dataclass(frozen=True)
class StoryCandidate:
    text: str = field(repr=False)
    language: str
    budget: Optional[NarrativeBudget] = None
    era: str = ""
    player: str = field(default="", repr=False)
    age: Optional[int] = None
    current_date: Optional[date] = None
    required_people: tuple[str, ...] = field(default=(), repr=False)
    protected_prefix: str = field(default="", repr=False)
    daily: bool = False
    absolute_overflow: bool = False
    truncated: bool = False
    unsafe: bool = False
    confirmed_conflict: bool = False
    invalid_review: bool = False
    advisory: bool = False
    # None is not an edit. An empty string denotes an edit without a usable source.
    edit_source: Optional[str] = field(default=None, repr=False)


@dataclass(frozen=True)
class Finding:
    code: str
    severity: Literal["hard", "warning"]
    confidence: Literal["high", "low"]
    evidence: Literal["explicit", "ambiguous"]
    action: Literal["block", "local_edit", "warn"]
    span: Optional[tuple[int, int]] = None


@dataclass(frozen=True)
class StoryDecision:
    findings: tuple[Finding, ...]

    @property
    def primary(self) -> Optional[Finding]:
        return self.findings[0] if self.findings else None

    @property
    def action(self) -> str:
        return self.primary.action if self.primary else "accept"


def _block(code: str) -> StoryDecision:
    return StoryDecision((Finding(code, "hard", "high", "explicit", "block"),))


_DAILY_HEADING = re.compile(
    r"^(?:#{1,6}\s+|第[ \t　]*[\d零〇一二两三四五六七八九十百千万]+[ \t　]*[章节天日幕篇回周轮](?=[:：·\s]|$))"
)
_ISO_DATE = re.compile(r"\btoday is (\d{4})-(\d{2})-(\d{2})\b", re.I)


_AGE = re.compile(
    r"(?:今年|现年|现在|如今|眼下|此刻)(?:已经|刚满|已满|才|已)?\s*"
    r"(\d{1,3}|[一二两三四五六七八九十]{1,3})岁了?"
    r"|\s+is (?:now )?(\d{1,3}) years? old(?: today)?",
    re.I,
)


def _edit_number(raw: str) -> Optional[int]:
    from src.game.continuity_ledger import _chinese_number

    if len(raw) > 4:
        return None
    if raw.isdecimal():
        return int(raw)
    # The legacy parser tolerates malformed tens. Never promote those to evidence.
    if "十" in raw and not re.fullmatch("[^十]?十[^十]?", raw):
        return None
    return _chinese_number(raw.replace("〇", "零"))


def _edit_value(clause: str, name: str) -> Optional[tuple[int, ...]]:
    from src.game.continuity_ledger import _DATE_ANCHOR

    age = _AGE.fullmatch(clause, len(name)) if name and clause.startswith(name) else None
    if age:
        years = _edit_number(age[1] or age[2])
        return (years,) if years is not None else None

    anchor = _DATE_ANCHOR.match(clause)
    if anchor:
        fields = re.sub(
            r"[零〇一二两三四五六七八九十]+", lambda m: str(_edit_number(m[0])), clause[anchor.end():]
        )
        stamp = re.fullmatch(r"\s*(\d{1,4})年(\d{1,2})月(\d{1,2})日", fields)
    else:
        stamp = _ISO_DATE.fullmatch(clause)
    if stamp:
        try:
            day = date(int(stamp[1]), int(stamp[2]), int(stamp[3]))
        except ValueError:
            return None
        return day.year, day.month, day.day
    return None


_Values = Counter[tuple[int, ...]]


def _edit_values(
    text: str, candidate: StoryCandidate, *, source: bool,
) -> Optional[tuple[_Values, _Values]]:
    """Count values attributed to the player or today, independently of typography."""
    from src.game.continuity_ledger import _AGE_TIME_MARKERS, _CURRENT_AGE_MARKERS

    values, direct_claims = _Values(), _Values()
    # A quoted Markdown paragraph includes continuation lines up to a blank line.
    direct = re.sub(r"(?ms)^[ \t]*>.*?(?=^[ \t\r]*$|\Z)", "", mask_quoted_passages(text))
    if source:
        if not direct.strip():
            return None
        # Only broaden the evidence of inheritance, never the trigger in the draft.
        direct = re.sub(r"[^\S\n]+", " ", direct)
        direct = re.sub(r"(?<=[\u3400-\u9fff\d]) (?=[\u3400-\u9fff\d])", "", direct)
    depth = 0
    name = candidate.player
    current = True
    # Cache only exact clause queries within this scan. Qualification and
    # multiplicity depend on each occurrence and must still be evaluated.
    parse = lru_cache(_edit_value)
    conflicts = lru_cache(partial(_conflicts, candidate))
    for part in _CLAUSE.finditer(direct):
        # Unrecognized document boundaries weaken the attribution, not the whole story.
        for char in part[0]:
            if char in ">`":
                return None if source else (values, direct_claims)
            category = unicodedata.category(char)
            if category in {"Pi", "Ps"}:
                depth += 1
            elif category in {"Pf", "Pe"} and depth:
                depth -= 1
        if depth:
            continue
        clause = part.group().strip()
        key = parse(clause, name)
        if source and name and key is None and direct.endswith((name + "，", name + ","), 0, part.start()):
            key = parse(name + part[0].rstrip(), name)
        if key is None:
            # If the player's age cannot be parsed (e.g. written out in English),
            # we cannot establish novelty by assuming a missing numeric value.
            if source and name and clause.startswith(name) and re.fullmatch(
                r" is .+ years? old(?: today)?", clause[len(name):], re.I,
            ):
                return None
            for marker in _AGE_TIME_MARKERS.finditer(clause):
                current = marker.group() in _CURRENT_AGE_MARKERS
            continue
        values[key] += 1
        if (
            current and not direct.startswith(("?", "？"), part.end())
            and (not part.start() or direct[part.start() - 1] not in ",，")
            and conflicts(clause)
        ):
            direct_claims[key] += 1
    return None if source and depth else (values, direct_claims)


def _new_edit_conflict(candidate: StoryCandidate) -> bool:
    source = candidate.edit_source
    if not source or not source.strip() or len(source) > ABSOLUTE_MAX_NARRATIVE_CHARS:
        return False
    previous = _edit_values(source, candidate, source=True)
    current = _edit_values(candidate.text, candidate, source=False)
    if previous is None or current is None:
        return False
    # A changed time frame alone is not a new value. A repeated statement after
    # a flashback can add both a mention and a direct assertion of that value.
    old_mentions, old_direct = previous
    mentions, direct = current
    return bool((mentions - old_mentions) & (direct - old_direct))


def _conflicts(candidate: StoryCandidate, text: str) -> bool:
    from src.game.continuity_ledger import _chinese_number, anchored_date_conflict

    today, name = candidate.current_date, candidate.player
    if not today and not (name and candidate.age is not None):
        return False
    direct = mask_quoted_passages(text)
    for part in asserted_clause_matches(direct, text):
        if direct.startswith(("?", "？"), part.end()):
            continue
        clause = part.group().strip()
        if today:
            if anchored_date_conflict(part, today, source=text):
                return True
            iso = _ISO_DATE.fullmatch(clause)
            if iso and tuple(map(int, iso.groups())) != (today.year, today.month, today.day):
                return True
        # Require the complete subject and predicate. A name suffix in a
        # different subject or a report about the player is not proof.
        if name and candidate.age is not None and clause.startswith(name):
            claim = _AGE.fullmatch(clause, len(name))
            if claim:
                raw = claim[1] or claim[2]
                observed = int(raw) if raw.isdecimal() else _chinese_number(raw)
                if observed is not None and observed != candidate.age:
                    return True
    return False


def _daily_heading(text: str, language: str) -> Optional[Literal["explicit", "ambiguous"]]:
    if _DAILY_HEADING.match(text):
        return "explicit"
    first = DAILY_PARAGRAPH_SEPARATOR.split(text, maxsplit=1)[0].strip()
    marker = DAILY_HEADING_PREFIX.match(first)
    if marker:
        # A standalone date or delimited chapter marker is a header. Dates
        # and ordinals can also introduce ordinary running prose.
        end = marker.end()
        if end == len(first) or (
            first.startswith("第") and (first[end].isspace() or first[end] in ":：·")
        ):
            return "explicit"
        return "ambiguous"
    return "ambiguous" if resembles_daily_title(first, language) else None


def evaluate_story(candidate: StoryCandidate) -> StoryDecision:
    """Recommendations only. No edits, prompt generation, retries or persistence."""
    text, budget = candidate.text, candidate.budget
    if candidate.truncated:
        return _block("truncated")
    if candidate.unsafe:
        return _block("safety")
    if (
        candidate.absolute_overflow
        or len(text) > ABSOLUTE_MAX_NARRATIVE_CHARS
        or (
            budget
            and (
                budget.exceeds_absolute_limit(text)
                or measure_narrative_length(text, budget.language) > budget.length.target_max
            )
        )
    ):
        return _block("over_limit")
    if not text.strip():
        return _block("empty")
    stripped = text.lstrip()
    heading = _daily_heading(stripped, candidate.language) if candidate.daily else None
    if (
        not any(c.isalpha() for c in text)
        or not is_plain_narrative(text)
        or heading == "explicit"
    ):
        return _block("format")
    if not text.startswith(candidate.protected_prefix):
        return _block("changed_prefix")
    if candidate.invalid_review:
        return _block("invalid_review")
    if any(person not in text for person in candidate.required_people):
        return _block("required_cast")
    if candidate.confirmed_conflict:
        return _block("fact")
    conflict = _conflicts(candidate, text)
    if conflict and (candidate.edit_source is None or _new_edit_conflict(candidate)):
        return _block("fact")

    # The active safety policy also applies to shadow recommendations.
    if find_unsafe_professional_claims(text):
        return _block("safety")
    warnings: dict[str, Finding] = {}
    edits: list[Finding] = []
    if conflict:
        warnings["fact"] = Finding("fact", "warning", "low", "ambiguous", "warn")
    if candidate.advisory:
        warnings["advisory"] = Finding("advisory", "warning", "low", "ambiguous", "warn")
    for code, span, explicit in sentence_evidence(text, candidate.era):
        if explicit:
            if span[0] < len(candidate.protected_prefix):
                return _block("protected_edit")
            edits.append(Finding(code, "hard", "high", "explicit", "local_edit", span))
        elif code not in warnings:
            warnings[code] = Finding(code, "warning", "low", "ambiguous", "warn", span)
    # Unpunctuated prose can be complete. Preserve explicit findings first.
    if needs_ending_review(text):
        warnings["uncertain_ending"] = Finding(
            "uncertain_ending", "warning", "low", "ambiguous", "warn"
        )
    if heading == "ambiguous":
        warnings["uncertain_heading"] = Finding(
            "uncertain_heading", "warning", "low", "ambiguous", "warn"
        )
    return StoryDecision((*edits, *warnings.values()))
