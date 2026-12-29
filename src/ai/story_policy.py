"""Side-effect free decisions on one candidate and its immutable request boundaries."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Optional

from src.ai.budgets import ABSOLUTE_MAX_NARRATIVE_CHARS, NarrativeBudget, measure_narrative_length
from src.ai.daily_opening import DAILY_HEADING_PREFIX, DAILY_PARAGRAPH_SEPARATOR, resembles_daily_title
from src.ai.ending_review import needs_ending_review
from src.ai.narrative_body import is_plain_narrative
from src.ai.narrative_evidence import asserted_clause_matches, mask_quoted_passages, sentence_evidence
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


def _conflicts(candidate: StoryCandidate) -> bool:
    from src.game.continuity_ledger import _chinese_number, anchored_date_conflict

    today, name = candidate.current_date, candidate.player
    if not today and not (name and candidate.age is not None):
        return False
    direct = mask_quoted_passages(candidate.text)
    for part in asserted_clause_matches(direct, candidate.text):
        if direct.startswith(("?", "？"), part.end()):
            continue
        clause = part.group().strip()
        if today:
            if anchored_date_conflict(part, today, source=candidate.text):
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
    if candidate.confirmed_conflict or _conflicts(candidate):
        return _block("fact")

    # The active safety policy also applies to shadow recommendations.
    if find_unsafe_professional_claims(text):
        return _block("safety")
    warnings: dict[str, Finding] = {}
    edits: list[Finding] = []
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
