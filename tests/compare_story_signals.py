"""Exercise the public delivery policy with the original English regression corpus.

The terms and control examples below are independent test inputs. Do not import
the production patterns or the retired word-sense classifier into this oracle.
"""
from __future__ import annotations

import re

from src.ai.narrative_evidence import meta_evidence
from src.ai.quick_validator import QuickValidator, quick_validate_story

_WORDS = re.compile(
    r"\b(game|simulation|system|stats|energy points|mood value|player|NPC|quest|level|XP|"
    r"save|load|restart|turn|option|storyline)\b", re.I,
)
_CONTROLS = re.compile(
    r"\b(?:Click (?:Save|Load|End Turn|Next Level)|End your turn|Press Save|"
    r"Skip (?:this|the next) turn|Choose Level|Save to a new slot|"
    r"level[-‑ ]up (?:button|icon|control|menu))\b", re.I,
)
_EXTRA = " Press Save. End your turn."


def _positions(text: str) -> tuple[list[tuple[int, int]], set[tuple[int, int]]]:
    """Every occurrence must retain its own position and disposition."""
    signals = meta_evidence(text)
    words = [m.span() for m in _WORDS.finditer(text)]
    edits = set(signals.controls)
    warnings = set(signals.advisories)
    assert edits.isdisjoint(warnings) and set(words) <= edits | warnings, text
    for command in _CONTROLS.finditer(text):
        assert any(command.start() <= a < b <= command.end() for a, b in edits), text
    result = QuickValidator().narrative_boundaries(text, {}, "en")
    assert result.passed == (not edits and not signals.commentary), text
    assert {(a, b) for a, b, _ in result.repair_spans} == edits | set(signals.commentary)
    assert ("ambiguous_meta_word" in result.warnings) == bool(warnings)
    # A new, independent command cannot promote or suppress a signal in the draft.
    augmented = meta_evidence(text + _EXTRA)
    expected = {(len(text) + m.start(), len(text) + m.end()) for m in _WORDS.finditer(_EXTRA)}
    assert set(augmented.controls) == edits | expected, text
    assert augmented.advisories == signals.advisories, text
    return words, edits


def control_words(text: str) -> list[str]:
    """Only these vocabulary hits are allowed to require an edit."""
    _, edits = _positions(text)
    return [f"'{text[a:b]}'" for a, b in sorted(edits)]


def advisory_words(text: str) -> list[str]:
    """The entire passage must pass the narrative boundary check unchanged."""
    words, edits = _positions(text)
    assert not edits, text
    return [f"'{text[a:b]}'" for a, b in words]


def signal_words(text: str) -> list[str]:
    """For mixed batches check exact signal coverage and explicit controls."""
    words, _ = _positions(text)
    return [f"'{text[a:b]}'" for a, b in words]


def check_prior_count(text: str, prior: int) -> None:
    """Prior counts are minimum signal coverage, never a requirement to reject."""
    words, edits = _positions(text)
    if prior == 0:
        assert not set(words) & edits, text
    else:
        assert len(words) >= prior, text


def assert_disposition(text: str, *, edit: bool) -> None:
    """Test the public result and the precise location of an independent control."""
    result = quick_validate_story(text, language="en")
    assert bool(result.repair_spans) == edit, text
    if edit:
        assert not result.passed and any(f.code == "FORBIDDEN_META_WORD" for f in result.hard_findings)
    else:
        assert result.passed and "ambiguous_meta_word" in result.warnings, text
        assert not any(f.code == "FORBIDDEN_META_WORD" for f in result.hard_findings)
        control = text + " Click End Turn."
        augmented = quick_validate_story(control, language="en")
        assert augmented.repair_spans == [(len(text) + 11, len(text) + 15, "FORBIDDEN_META_WORD")], control
