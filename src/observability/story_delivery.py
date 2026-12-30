"""One anonymous summary per durable story worker. Never join by request IDs.

A subscriber can reconnect, a player can supply request headers, and every
speculative loop uses the same internal operation ID. Count inside the worker
and seal the counters before handing work to independent media jobs.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterator, Mapping, Optional, TypeVar

from typing_extensions import ParamSpec

_LOG = logging.getLogger("story.delivery")
MODELS = {"deepseek-v4-flash", "deepseek-v4-pro", "gpt-4", "gpt-4o-mini", "gpt-4o"}
EDITS = {"whole_edit", "selected_edit"}
WEEKLY_CHOICES = {"weekly_choice", "weekly_custom_choice"}
_STANDALONE = {*EDITS, *WEEKLY_CHOICES, "opening"}
ENTRIES = {
    *EDITS,
    *WEEKLY_CHOICES,
    "opening",
    "daily",
    "first_day",
    "weekly",
    "regeneration",
    "prefetch",
    "demanded_prefetch",
    "scheduled",
    "resume_options",
    "existing",
}


def _choice(value: Any, allowed: set[str]) -> str:
    return value if type(value) is str and value in allowed else "unknown"


def dimensions(
    loop: Any, entry: str = "", *, language: Optional[str] = None
) -> dict[str, str]:
    if not entry:
        timeline = getattr(getattr(loop, "player_state", None), "timeline", None)
        if isinstance(timeline, dict) and timeline.get("version") == 2:
            entry = "first_day" if timeline.get("day_index") == 0 else "daily"
        else:
            entry = "weekly"
    if language is None:
        language = getattr(loop, "language", None)
    quality = getattr(loop, "quality_level", None)
    if quality is None:
        quality = getattr(getattr(loop, "ai_generator", None), "quality_level", None)
    return {
        "entry": _choice(entry, ENTRIES),
        "quality_level": _choice(getattr(quality, "value", quality), {"fast", "expert", "master"}),
        "language": _choice(language, {"zh", "en"}),
    }


def _write(event: str, start: float, fields: dict[str, Any]) -> None:
    try:
        _LOG.info(
            event,
            extra={
                "event": event,
                "schema_version": 1,
                "duration_ms": max(0.0, round((time.monotonic() - start) * 1000, 2)),
                **fields,
            },
        )
    except Exception:
        # A formatter or sink failure after commit must never trigger a retry.
        return


@dataclass
class _Counts:
    model: str = "none"
    body_source: str = "unknown"
    first_retained: Optional[bool] = None
    option_fallback: Optional[bool] = None
    option_repaired: Optional[bool] = None
    truncated: bool = False
    overlength: bool = False
    continuations: int = 0
    rewrites: int = 0
    repairs: int = 0
    calls: int = 0
    prose_calls: int = 0
    validation_calls: int = 0
    option_calls: int = 0
    usage_calls: int = 0
    known_tokens: int = 0
    prompt_tokens: Optional[int] = 0
    completion_tokens: Optional[int] = 0
    cached_prompt_tokens: Optional[int] = 0
    uncached_prompt_tokens: Optional[int] = 0
    incomplete: bool = False


class _Delivery:
    def __init__(self, loop: Any, entry: str, *, language: Optional[str] = None) -> None:
        self.group = dimensions(loop, entry, language=language)
        self.owner = threading.get_ident()
        self.started = time.monotonic()
        self.claimed = entry not in {"prefetch", "demanded_prefetch"}
        self.finished = False
        self.counts = _Counts()
        self.model_lock = threading.Lock()
        self.candidate_prose_start = 0
        self.scheduled_rewrite_pending = False
        self.first_continued: Optional[bool] = None
        self.unanchored_replay: Optional[bool] = None
        self.completed_prose = False
        # Never serialized with player delivery metrics. Only the synthetic
        # release check opts in and retains numeric measurements of returned drafts.
        self.smoke_drafts: Optional[list[dict[str, Any]]] = None

    def complete_standalone(self, outcome: str, *, template: bool = False) -> None:
        """Opening and manual edits publish the final completed response."""
        c = self.counts
        if outcome in {"delivered", "ready"}:
            if template:
                c.body_source = "template"
                c.first_retained = False
            elif self.completed_prose:
                c.body_source = "model"
                c.first_retained = not (c.repairs or c.continuations)
            if c.option_calls:
                c.option_fallback = bool(c.option_fallback)
                c.option_repaired = bool(c.option_repaired)
        self.finish(outcome)

    def finish(self, outcome: str) -> None:
        if self.group["entry"] in EDITS | WEEKLY_CHOICES and not self.counts.calls:
            # A local conflict or a saved receipt is not a model job.
            return
        if self.finished or not self.claimed:
            return
        self.finished = True
        _write(
            "story_delivery",
            self.started,
            {
                **self.group,
                "outcome": outcome,
                **asdict(self.counts),
                **({"unanchored_replay": self.unanchored_replay} if self.unanchored_replay is not None else {}),
            },
        )


_CURRENT: ContextVar[Optional[_Delivery]] = ContextVar("story_delivery", default=None)
_PHASE: ContextVar[str] = ContextVar("story_delivery_phase", default="other")
_DELIVERY_THREAD: ContextVar[Optional[int]] = ContextVar("story_delivery_thread", default=None)
_T = TypeVar("_T")
_P = ParamSpec("_P")


def _current() -> Optional[_Delivery]:
    current = _CURRENT.get()
    if current is None or current.finished:
        return None
    thread = threading.get_ident()
    if current.owner != thread and (current.counts.incomplete or thread != _DELIVERY_THREAD.get()):
        return None
    return current


@contextmanager
def delivery_scope(
    loop: Any, entry: str = "", *, language: Optional[str] = None
) -> Iterator[_Delivery]:
    current = _Delivery(loop, entry, language=language)
    token = _CURRENT.set(current)
    phase = _PHASE.set("other")
    try:
        yield current
    finally:
        _PHASE.reset(phase)
        _CURRENT.reset(token)
        current.finish("failed")


@contextmanager
def model_phase(name: str) -> Iterator[None]:
    """Tag unbudgeted legacy calls as well as budgeted calls."""
    token = _PHASE.set(name)
    try:
        yield
    finally:
        _PHASE.reset(token)


def bind_delivery_worker(work: Callable[_P, _T]) -> Callable[_P, _T]:
    """Only the explicitly awaited child worker may inherit this delivery."""
    current = _current()
    if current is None:
        return work

    def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        scope = _CURRENT.set(current)
        owner = _DELIVERY_THREAD.set(threading.get_ident())
        try:
            return work(*args, **kwargs)
        finally:
            _DELIVERY_THREAD.reset(owner)
            _CURRENT.reset(scope)

    return run


def note_existing(*, options_only: bool = False, timed_out: bool = False) -> None:
    current = _current()
    if current is not None:
        if current.group["entry"] in {"daily", "first_day", "weekly"}:
            current.group["entry"] = "resume_options" if options_only else "existing"
        current.counts.body_source = "existing"
        if options_only:
            current.counts.option_fallback = bool(timed_out or current.counts.option_fallback)
            current.counts.option_repaired = bool(timed_out or current.counts.option_repaired)
            current.counts.incomplete |= timed_out


def scheduled_attempt(index: int = 0) -> None:
    current = _current()
    if current is not None:
        if current.group["entry"] in {"daily", "first_day", "weekly"}:
            current.group["entry"] = "scheduled"
        current.counts.option_fallback = current.counts.option_repaired = None
        current.scheduled_rewrite_pending = index > 0


def scheduled_result(*, overlength: bool = False, template: bool = False) -> None:
    current = _current()
    if current is not None:
        counts = current.counts
        if overlength:
            counts.overlength = True
            return
        counts.body_source = "template" if template else "model"
        counts.first_retained = not (template or counts.rewrites or counts.continuations)
        counts.option_fallback = bool(template or counts.option_fallback)
        counts.option_repaired = bool(counts.option_repaired)


def note_unanchored_replay(replayed: bool) -> None:
    """An exact restart on any unanchored prose continuation is an observation only."""
    current = _current()
    if current is not None and current.claimed and type(replayed) is bool:
        with current.model_lock:
            current.unanchored_replay = replayed or current.unanchored_replay is True


def note_overlength() -> None:
    current = _current()
    if current is not None and current.group["entry"] in _STANDALONE:
        current.counts.overlength = True


def observe_model(event: Mapping[str, Any]) -> None:
    current = _current()
    if current is None or not current.claimed:
        return
    if event.get("phase") != "provider" or event.get("provider") != "openai-compatible":
        return
    # Weekly summary and fact extraction are awaited in parallel.
    with current.model_lock:
        _record_provider_call(current, event)


def _record_provider_call(current: _Delivery, event: Mapping[str, Any]) -> None:
    counts = current.counts
    model = _choice(event.get("model"), MODELS)
    counts.model = model if counts.model in ("none", model) else "mixed"
    counts.calls += 1
    category = event.get("budget_category") or _PHASE.get()
    if category == "prose":
        counts.prose_calls += 1
        if current.scheduled_rewrite_pending:
            # The first send owns the rewrite, even if it fails or the SDK retries.
            counts.rewrites += 1
            current.scheduled_rewrite_pending = False
        if current.group["entry"] in _STANDALONE:
            # Each new client call starts a draft, including a failed repair.
            # Retries and echoed continuations belong to the same draft.
            if not event.get("retry_index") and not event.get("continuation_index"):
                counts.repairs += int(counts.prose_calls > 1)
            if event.get("outcome") == "success" and event.get("finish_reason") == "stop":
                current.completed_prose = True
        if event.get("finish_reason") == "length" or event.get("error_kind") == "truncated":
            counts.truncated = True
        if event.get("continuation_index"):
            counts.continuations += 1
    elif category == "validation":
        counts.validation_calls += 1
    elif category == "option":
        counts.option_calls += 1
    usage = event.get("total_tokens")
    if type(usage) is int and usage >= 0:
        counts.known_tokens += usage
        counts.usage_calls += 1
    values = event.get("token_usage") or {}
    # Check each attempt before summing. Two invalid splits can cancel out.
    hit, miss = values.get("prompt_cache_hit_tokens"), values.get("prompt_cache_miss_tokens")
    prompt, output = values.get("prompt_tokens"), values.get("completion_tokens")
    if counts.uncached_prompt_tokens is not None:
        if (
            type(hit) is int
            and type(miss) is int
            and type(prompt) is int
            and type(output) is int
            and min(hit, miss, prompt, output) >= 0
            and hit + miss == prompt
            and prompt + output == usage
        ):
            counts.uncached_prompt_tokens += miss
        else:
            counts.uncached_prompt_tokens = None
    for name, key in (
        ("prompt_tokens", "prompt_tokens"),
        ("completion_tokens", "completion_tokens"),
        ("cached_prompt_tokens", "prompt_cache_hit_tokens"),
    ):
        current_value, part = getattr(counts, name), values.get(key)
        if type(part) is not int or part < 0:
            setattr(counts, name, None)
        elif current_value is not None:
            setattr(counts, name, current_value + part)


def note_option_repair() -> None:
    current = _current()
    if current is not None:
        current.counts.option_repaired = True


def note_option_fallback(missing: int) -> None:
    current = _current()
    if current is not None and missing > 0:
        current.counts.option_fallback = current.counts.option_repaired = True


def observe_signal(signal: Mapping[str, Any]) -> None:
    current = _current()
    if current is None:
        return
    event, phase, outcome = signal["event"], signal["phase"], signal["outcome"]
    if event == "prefetch_operation":
        if phase == "generation" and outcome == "started":
            current.claimed = True
            current.started = time.monotonic()
        elif phase == "save" and outcome == "completed" and signal.get("persisted") is True:
            current.finish("ready")
        elif outcome in ("stale", "failed"):
            current.finish(outcome)
    elif event == "story_operation":
        if phase == "delivery" and outcome == "completed" and signal.get("persisted") is True:
            current.finish("delivered")
        elif outcome == "failed":
            # A stale source rejected before inference is only a failed
            # subscription. A late conflict still owes its provider usage.
            if signal.get("exception_type") == "EventGenerationConflict" and not current.counts.calls:
                current.claimed = False
            current.finish("failed")

    counts = current.counts
    if event == "story_candidate" and outcome == "started":
        current.candidate_prose_start = counts.prose_calls
        counts.option_fallback = counts.option_repaired = None
    elif event == "story_candidate" and outcome in {"passed", "failed"}:
        if current.smoke_drafts is not None and signal.get("feature") == "release_model_smoke":
            units, attempt, kind = signal.get("count"), signal.get("attempt"), signal.get("reason")
            if (
                outcome == "passed" and phase == "provider"
                and type(units) is int and units > 0 and type(attempt) is int and attempt > 0
                and kind in ("initial", "repair", "rewrite")
            ):
                current.smoke_drafts.append({"attempt": attempt, "kind": kind, "units": units})
        # A rejected revision still cost a generation. Count each logical attempt
        # once, excluding pre-dispatch refusal and extra transport retries.
        if counts.prose_calls == current.candidate_prose_start:
            return
        if outcome == "passed" and current.first_continued is None:
            current.first_continued = bool(counts.continuations)
        if signal.get("reason") == "repair":
            counts.repairs += 1
        elif signal.get("reason") == "rewrite":
            counts.rewrites += 1
    elif event == "story_validation" and phase in {"shape", "opening"}:
        codes = signal.get("finding_codes")
        if isinstance(codes, list) and "story_too_long" in codes:
            counts.overlength = True
    elif event == "story_validation" and phase == "options":
        if outcome in ("passed", "repairing", "repaired"):
            counts.option_fallback = bool(counts.option_fallback or signal.get("used_fallback"))
            counts.option_repaired = bool(counts.option_repaired or outcome != "passed")
    elif event == "story_fallback" and outcome == "accepted":
        # Both a retained model draft and a local template have fallback choices.
        counts.option_fallback = True
        if signal.get("reason") == "safe_first_day":
            counts.body_source = "template"
        elif signal.get("reason") in ("soft_warning", "historical"):
            counts.body_source = "retained"
    elif event == "story_generation" and phase == "accepted" and outcome == "passed":
        if counts.body_source == "unknown":
            counts.body_source = "model"
        if type(signal.get("first_retained")) is bool:
            counts.first_retained = bool(
                signal["first_retained"]
                and not current.first_continued
                and counts.body_source != "template"
            )


WAIT_SOURCES = {"preview", "generated", "shared", "existing", "prefetch", "replayed", "unresolved"}


def operation_source(operation: Any, started: bool) -> str:
    """Classify at subscription time, before a slow reader can turn a join into a replay."""
    if getattr(getattr(operation, "key", None), "resolved_mode", None) == "return_existing":
        return "existing"
    if started:
        return "generated"
    return "replayed" if operation.status in ("completed", "failed") else "shared"


class SubscriberWait:
    """Time to a terminal payload on one server subscription, including queueing."""

    def __init__(
        self, loop: Any, transport: str, entry: str = "", *,
        configured_model: Optional[str] = None, language: Optional[str] = None,
    ) -> None:
        self.start = time.monotonic()
        self.group = dimensions(loop, entry, language=language)
        configured = configured_model or getattr(
            getattr(getattr(loop, "ai_generator", None), "ai_client", None), "model", None
        )
        self.group["configured_model"] = _choice(configured, MODELS)
        self.group["transport"] = _choice(transport, {"sse", "sync"})
        self.source = "unresolved"

    def finish(self, source: Optional[str] = None, outcome: str = "delivered") -> None:
        _write(
            "story_wait",
            self.start,
            {
                **self.group,
                "source": _choice(self.source if source is None else source, WAIT_SOURCES),
                "outcome": _choice(outcome, {"delivered", "failed", "timeout"}),
            },
        )
