"""Best effort pairs of legacy gate outcomes and independent story decisions."""

from __future__ import annotations

import logging
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from datetime import date, timedelta
from queue import Full, Queue
from threading import Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Optional, Union

if TYPE_CHECKING:
    from src.ai.budgets import CallCategory, GenerationCallTracker, NarrativeBudget
    from src.ai.consistency_validator import ValidationResult
    from src.ai.models import EventOption
    from src.ai.story_policy import StoryCandidate

_LOG = logging.getLogger("diagnostic.story_policy_shadow")
_COMPARISON_WINDOW_SECONDS = 0.25
_MODELS = {"deepseek-v4-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"}
_ENTRIES = {
    "round",
    "first_day",
    "daily",
    "weekly",
    "legacy",
    "legacy_choice",
    "preset",
    "safe_first_day",
    "smoke_opening",
    "smoke_continuation",
    "prefetch",
    "daily_regenerate",
    "selection",
    "opening",
    "rewrite",
    "regenerate",
    "choice",
    "custom_choice",
    "scheduled",
    "resume",
    "continuation",
}
_PHASES = {
    "options",
    "normalize",
    "quick",
    "review",
    "length",
    "provider_part",
    "harness",
    "cache_read",
    "cache_write",
    "assembled",
    "selected",
    "fixture",
}
_ACTIONS = {"accept", "warn", "reject", "normalize", "cut", "filter"}
_AUTHORITY = {
    "identity_role_conflict",
    "canonical_name_conflict",
    "completed_event_rollback",
    "deceased_active",
}


# A shared generator may serve several callers concurrently. Keep only a fixed
# routing label in the caller's context, never an operation ID or mutable tracker.
_SOURCE: ContextVar[str] = ContextVar("story_shadow_source", default="")


@contextmanager
def shadow_source(
    source: Literal["daily_regenerate", "prefetch", "choice", "custom_choice"],
) -> Iterator[None]:
    token = _SOURCE.set(source)
    try:
        yield
    finally:
        _SOURCE.reset(token)


@dataclass(frozen=True)
class _Pair:
    entry: str
    phase: str
    old_action: str
    model: str
    quality: str
    candidate: StoryCandidate
    deadline: float
    options: tuple[str, ...] = field(default=(), repr=False)


def _percent() -> int:
    value = os.getenv("STORY_POLICY_SHADOW_PERCENT", "0")
    if not value.isascii() or not value.isdecimal() or len(value) > 3:
        return 0
    percent = int(value)
    return percent if percent <= 100 else 0


# A literal marker can occur in a warning, an assertion or a double negative.
# This diagnostic cannot infer scope or authorize changes to the text.
_NEGATION_MARKER = re.compile(r"[不非无没未]|\b(?:no|not|never)\b|n['’]t\b", re.I)


def _claim_marker(text: str) -> Optional[str]:
    from src.ai.professional_risk import find_unsafe_professional_claims

    marks = {bool(_NEGATION_MARKER.search(s)) for s in find_unsafe_professional_claims(text)}
    if len(marks) == 2:
        return "mixed"
    if not marks:
        return None
    return "present" if True in marks else "absent"


def _compare(pair: _Pair, dropped: int) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event": "story_policy_shadow",
        "version": 1,
        "entry": pair.entry,
        "phase": pair.phase,
        "language": pair.candidate.language,
        "model": pair.model,
        "quality": pair.quality,
        "old_action": pair.old_action,
        "dropped": dropped,
        "outcome": "timeout",
    }
    try:
        if pair.options:
            from src.ai.story_cache import is_interface_option

            if monotonic() < pair.deadline:
                warning = any(map(is_interface_option, pair.options))
                if monotonic() < pair.deadline:
                    payload.update(outcome="compared", new_action="warn" if warning else "accept")
                    if warning:
                        payload["reason"] = "game_control"
            return payload
        from src.ai.story_policy import evaluate_story

        if monotonic() < pair.deadline:
            result = evaluate_story(pair.candidate)
            if monotonic() < pair.deadline:
                payload.update(outcome="compared", new_action=result.action)
                finding = result.primary
                if finding:
                    payload.update(
                        reason=finding.code,
                        confidence=finding.confidence,
                        severity=finding.severity,
                        evidence_type=finding.evidence,
                    )
                    if finding.code == "safety" and not pair.candidate.unsafe:
                        # Optional context must not erase an existing safety decision.
                        try:
                            marker = _claim_marker(pair.candidate.text)
                            if marker and monotonic() < pair.deadline:
                                payload["claim_negation_marker"] = marker
                        except Exception:
                            return payload
    except Exception:
        # Neither exception messages nor request context may reach this stream.
        payload["outcome"] = "error"
    return payload


# One executing and at most seven waiting per process. No futures or executor
# exit hooks that could hold a request (or process shutdown) open for telemetry.
_PENDING: Queue[_Pair] = Queue(maxsize=7)
_LOCK = Lock()
_worker: Optional[Thread] = None
_dropped = 0


def _next_report() -> Optional[dict[str, Any]]:
    global _dropped
    pair = _PENDING.get()
    with _LOCK:
        dropped, _dropped = _dropped, 0
    return _compare(pair, dropped) if _percent() else None


def _run() -> None:
    global _dropped
    while True:
        missed = 1
        try:
            # Only fixed categories survive this call, even while logging stalls.
            payload = _next_report()
            if payload and _percent():
                missed += payload["dropped"]
                _LOG.info("story_policy_shadow", extra={"event_data": payload, **payload})
        except Exception:
            # Preserve the pending count if even the diagnostic could not be written.
            with _LOCK:
                _dropped += missed
        finally:
            _PENDING.task_done()


def _submit(pair: _Pair) -> None:
    global _worker, _dropped
    with _LOCK:
        if _worker is None or not _worker.is_alive():
            _worker = Thread(
                target=Context().run, args=(_run,), daemon=True, name="story-policy-shadow"
            )
            _worker.start()
        try:
            _PENDING.put_nowait(pair)
        except Full:
            _dropped += 1


def _era(settings: dict[str, Any]) -> str:
    from src.ai.harness.era_validator import _HISTORICAL_ERA
    from src.ai.quick_validator import QuickValidator

    # Retain complete era sources. Other sections supply presence only:
    # an occupation can imply a realistic setting, a relative's name or
    # a hobby cannot date the story. Only the category enters the queue.
    sources = {"story_origin", "era", "world", "start_date"}
    projection = {k: v if k in sources else None for k, v in settings.items()}
    context = QuickValidator.extract_era_context(projection)
    return context["era_type"] or ("ancient" if _HISTORICAL_ERA.search(context["era"]) else "")


def _current_date(timeline: dict[str, Any]) -> Optional[date]:
    if timeline.get("version") != 2:
        return None
    try:
        start = timeline.get("start_date")
        if start and type(timeline.get("day_index")) is int:
            return date.fromisoformat(start) + timedelta(days=timeline["day_index"])
        return date.fromisoformat(timeline.get("current_date", ""))
    except (ValueError, TypeError, OverflowError):
        return None


def observe_provider_part(
    text: str,
    finish_reason: str,
    tracker: Optional[GenerationCallTracker],
    model: str,
    category: Optional[CallCategory],
) -> None:
    """Observe a single physical stop before any existing continuation handling."""
    try:
        if finish_reason not in {"length", "content_filter"}:
            return
        if not _percent() or tracker is None or category != "prose":
            return
        budget = tracker.budget
        observe_story(
            text,
            entry=budget.kind.value,
            phase="provider_part",
            language=budget.language,
            old_action="cut" if finish_reason == "length" else "filter",
            budget=budget,
            model=model,
        )
    except Exception:
        return


def observe_story(
    text: str,
    *,
    entry: str,
    phase: str,
    old_action: str,
    language: str,
    owner: Any = None,
    model: str = "",
    quality: str = "",
    budget: Optional[NarrativeBudget] = None,
    state: Optional[dict[str, Any]] = None,
    prefetch_state: Any = None,
    before_choice: bool = False,
    settings: Optional[dict[str, Any]] = None,
    player: str = "",
    protected_prefix: str = "",
    required_people: Optional[Union[list[str], set[str]]] = None,
    review: Optional[ValidationResult] = None,
    options: Optional[list[EventOption]] = None,
    deadline: Optional[float] = None,
    edit_source: str = "",
) -> None:
    """Sample a paired gate, never store live validators, request IDs or the mutable tracker."""
    try:
        percent = _percent()
        if not percent or (percent < 100 and secrets.randbelow(100) >= percent):
            return
        from src.ai.budgets import ABSOLUTE_MAX_NARRATIVE_CHARS
        from src.ai.story_policy import StoryCandidate

        if entry not in _ENTRIES or phase not in _PHASES or old_action not in _ACTIONS:
            return
        state = state or {}
        option_texts: tuple[str, ...] = ()
        if phase == "options":
            if not options or len(options) != 3:
                return
            option_texts = tuple(option.text for option in options)
            if any(type(value) is not str or len(value) > 200 for value in option_texts):
                return
            state = {"timeline": state.get("timeline")}
            if budget and budget.operation == "rewrite":
                entry = "rewrite"
        if prefetch_state is not None:
            source = prefetch_state if isinstance(prefetch_state, dict) else vars(prefetch_state)
            keys = ("player_name", "age", "character_settings", "next_age_day", "timeline")
            projected = {k: source[k] for k in keys if k in source}
            if before_choice and "age" in projected:
                # Compare tomorrow's age without advancing the live player or replaying the choice.
                from src.game.daily_timeline import advance_daily_timeline

                advance_daily_timeline(projected)
            state = {**projected, **state}
        settings = settings or state.get("character_settings") or {}
        timeline = state.get("timeline") or {}
        if entry == "round" and phase != "provider_part":
            entry = "weekly"
            if timeline.get("version") == 2:
                entry = "first_day" if timeline.get("day_index") == 0 else "daily"
            if _SOURCE.get() in {"daily_regenerate", "prefetch"}:
                entry = _SOURCE.get()
        elif entry == "choice" and _SOURCE.get() == "custom_choice":
            entry = "custom_choice"
        if owner is not None:
            if entry == "prefetch" and phase == "cache_write":
                language = language or getattr(owner, "language", "")
                owner = getattr(owner, "ai_generator", owner)
            client = getattr(owner, "ai_client", None) or getattr(owner, "client", None)
            model = getattr(client, "model", "")
            quality = getattr(owner, "quality_level", "")
        if budget:
            quality = budget.quality_level
        quality = getattr(quality, "value", quality)
        if (
            budget is None and entry == "prefetch" and phase == "cache_write" and old_action == "accept"
            and language in {"zh", "en"} and quality in {"fast", "expert", "master"}
        ):
            from src.ai.budgets import resolve_daily_round_budget

            # The reduced evidence above omits generation settings.
            projected_state = prefetch_state if prefetch_state is not None else state
            budget = resolve_daily_round_budget(projected_state, quality, language)
        name = player or state.get("player_name") or ""
        age = state.get("age")
        current_date = _current_date(timeline)
        if entry == "opening":
            age_info = settings.get("age")
            age = age_info.get("age") if isinstance(age_info, dict) else age_info
            # An opening uses the same immutable starting facts as its
            # prompt. Later chapters must use the advancing live timeline.
            origin = settings.get("story_origin")
            start = settings.get("start_date")
            if isinstance(origin, dict):
                age = origin.get("starting_age", age)
                start = origin.get("start_date", start)
            if type(start) is str and len(start) == 10:
                current_date = _current_date({"version": 2, "current_date": start})
        issues = review.issues if review else []
        if (
            type(text) is not str
            or len(protected_prefix) > ABSOLUTE_MAX_NARRATIVE_CHARS
            or len(required_people or ()) > 32
            or len(issues) > 64
        ):
            return
        people = tuple(required_people or ())
        if any(type(n) is not str or len(n) > 80 for n in people):
            return
        oversize = len(text) > ABSOLUTE_MAX_NARRATIVE_CHARS
        # An edit with an unavailable source must not look like a new generation.
        original = None
        if entry in {"rewrite", "selection"}:
            original = edit_source if (
                not oversize and type(edit_source) is str
                and len(edit_source) <= ABSOLUTE_MAX_NARRATIVE_CHARS
            ) else ""
        candidate = StoryCandidate(
            edit_source=original,
            text="" if oversize else text,
            absolute_overflow=oversize,
            language=language if language in {"zh", "en"} else "other",
            budget=budget,
            protected_prefix=protected_prefix,
            required_people=people,
            daily=timeline.get("version") == 2,
            player=name if type(name) is str and len(name) <= 80 else "",
            age=age if type(age) is int else None,
            current_date=current_date,
            era=_era(settings) if settings else "",
            truncated=old_action == "cut",
            unsafe=old_action == "filter"
            or any(i.dimension == "safety" and i.severity == "CRITICAL" for i in issues),
            invalid_review=any(i.rule_code == "invalid_review" for i in issues),
            confirmed_conflict=any(i.rule_code in _AUTHORITY for i in issues),
            advisory=bool(issues),
        )
        expires = monotonic() + _COMPARISON_WINDOW_SECONDS
        _submit(
            _Pair(
                entry,
                phase,
                old_action,
                model if type(model) is str and model in _MODELS else "other",
                quality if quality in {"fast", "expert", "master"} else "other",
                candidate,
                expires if deadline is None else min(expires, deadline),
                option_texts,
            )
        )
    except Exception:
        # Malformed optional inputs, sampling and worker startup are all isolated.
        return
