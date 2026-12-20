"""One metadata-only terminal diagnostic per synchronous story operation."""
from __future__ import annotations

import hashlib
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
from inspect import signature
from threading import Lock, local
from typing import Any, Callable, Optional, TypeVar

from typing_extensions import ParamSpec

from .diagnostics import diagnostic_context, emit_diagnostic
from .model_telemetry import ModelCallEvent
from .request_context import RequestContext, bind_current_context, current_request_context

_P = ParamSpec("_P")
_T = TypeVar("_T")
_PHASES = {"round", "resume", "choice", "rewrite", "regenerate", "custom", "opening"}
_ACTIONS = {
    "advisory": "advisories", "local_edit": "local_edits", "condense": "condensations",
    "reuse": "reused_candidates", "semantic": "semantic_reviews", "options": "options", "continuation": "continuations",
}


@dataclass
class _Usage:
    """Shared only by explicitly joined stages, never by arbitrary child tasks."""
    model_calls: int = 0
    failed_calls: int = 0
    retry_calls: int = 0
    continuation_calls: int = 0
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    missing_prompt_calls: int = 0
    missing_completion_calls: int = 0
    missing_total_calls: int = 0

    def __post_init__(self) -> None:
        self.lock = Lock()


@dataclass(frozen=True)
class _Delivery:
    delivery_id: str
    identity: Optional[RequestContext]
    first_digest: bytes = b""
    drafts: int = 0
    rejected_drafts: tuple[int, ...] = ()
    rewrite_sources: tuple[int, ...] = ()
    full_rewrites: int = 0
    advisories: int = 0
    local_edits: int = 0
    condensations: int = 0
    semantic_reviews: int = 0
    options: int = 0
    continuations: int = 0
    used_fallback: bool = False
    failed: bool = False
    reused_candidates: int = 0
    usage: _Usage = field(default_factory=_Usage)


class _Scope(local):
    # Synchronous call stack only. bind_current_context() may outlive the
    # generation or run a different story in a worker with the same request ID.
    delivery: Optional[_Delivery] = None


_scope = _Scope()
# Only the ID follows a deferred stream, never a mutable or stale accounting scope.
_origin: ContextVar[Optional[str]] = ContextVar("story_delivery_id", default=None)


def _active() -> Optional[_Delivery]:
    state = _scope.delivery
    if state and state.delivery_id != _origin.get():
        return None
    current = current_request_context()
    if state is None or state.identity is None or current is None:
        return state
    # Nested stages may fill in previously unknown IDs. A conflict between
    # known IDs always starts a separate operation, regardless of thread.
    for key in ("user_id", "game_id", "operation_id"):
        outer, inner = getattr(state.identity, key), getattr(current, key)
        if outer is not None and inner is not None and outer != inner:
            return None
    return state


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).digest()


def note_draft(text: str) -> None:
    """Register each complete candidate once, before any edits or validation."""
    state = _active()
    if state and isinstance(text, str) and text.strip():
        _scope.delivery = replace(state, drafts=state.drafts + 1, first_digest=state.first_digest or _digest(text))


def note_action(action: str) -> None:
    """Business decisions are separate from the provider attempts they incur."""
    state = _active()
    if state is None:
        return
    if action == "failed":
        _scope.delivery = replace(state, failed=True)
    elif action == "fallback":
        _scope.delivery = replace(state, used_fallback=True)
    elif action in ("rejected", "full_rewrite"):
        # Keep distinct blocked drafts even after the per-rewrite list fills.
        if 0 < state.drafts <= 64 and state.drafts not in state.rejected_drafts:
            state = replace(state, rejected_drafts=state.rejected_drafts + (state.drafts,))
        if action == "full_rewrite":
            state = replace(
                state, full_rewrites=state.full_rewrites + 1,
                rewrite_sources=(state.rewrite_sources + (state.drafts,))[:64],
            )
        _scope.delivery = state
    elif action in _ACTIONS:
        key = _ACTIONS[action]
        _scope.delivery = replace(state, **{key: getattr(state, key) + 1})


def bind_joined_usage(function: Callable[..., Any], *args: Any) -> Callable[[], Any]:
    """Propagate request identity and usage only where the caller joins before returning."""
    owner = _active()

    def invoke() -> Any:
        previous = _scope.delivery
        _scope.delivery = owner
        try:
            return function(*args)
        finally:
            _scope.delivery = previous

    return bind_current_context(invoke)


def note_model_call(event: ModelCallEvent) -> Optional[tuple[str, int]]:
    """Count provider attempts, excluding local JSON validation and budget refusals."""
    state = _active()
    if state is None or event.phase != "provider" or event.error_kind == "budget_exceeded":
        return None
    usage = state.usage
    with usage.lock:
        for key in ("prompt", "completion", "total"):
            value = getattr(event, f"{key}_tokens")
            if key == "total" and value is None:
                prompt, completion = event.prompt_tokens, event.completion_tokens
                if prompt is not None and prompt >= 0 and completion is not None and completion >= 0:
                    value = prompt + completion
            if value is None or value < 0:
                name = f"missing_{key}_calls"
                setattr(usage, name, getattr(usage, name) + 1)
            else:
                name = f"{key}_tokens"
                setattr(usage, name, (getattr(usage, name) or 0) + value)
        continuation = event.continuation_index or 0
        usage.model_calls += 1
        usage.failed_calls += int(event.outcome != "success")
        # AIClient includes the continuation index in retry_index.
        usage.retry_calls += int(event.retry_index > continuation)
        usage.continuation_calls += int(continuation > 0)
        return state.delivery_id, usage.model_calls


def _finish(state: _Delivery, phase: str, started: float, result: Any) -> None:
    if isinstance(result, dict):
        text = result.get("story_continuation")
    else:
        text = result if isinstance(result, str) else getattr(result, "event_description", None)
    text = text if isinstance(text, str) else ""
    success = not state.failed and bool(text.strip())
    fields = asdict(state)
    fields.update(fields.pop("usage"))
    fields.pop("identity")
    fields.pop("failed")
    first = fields.pop("first_digest")
    emit_diagnostic(
        "story_delivery", phase=phase, outcome="success" if success else "failed",
        duration_ms=round((time.monotonic() - started) * 1000, 2),
        rejection_coverage=min(64, state.drafts),
        first_draft_direct=(success and not state.used_fallback
                            and 1 not in state.rejected_drafts and first == _digest(text)),
        **fields,
    )


def observe_story_delivery(phase: str) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    """Nested stages contribute to the outer logical delivery, even on failure."""
    def decorate(function: Callable[_P, _T]) -> Callable[_P, _T]:
        parameters = signature(function) if phase in {"round", "resume"} else None

        def observe(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            if _active() is not None or phase not in _PHASES:
                return function(*args, **kwargs)
            started = time.monotonic()
            outer = _scope.delivery
            _scope.delivery = _Delivery(delivery_id=uuid.uuid4().hex, identity=current_request_context())
            origin = _origin.set(_scope.delivery.delivery_id)
            result = None
            try:
                result = function(*args, **kwargs)
                return result
            finally:
                state = _scope.delivery
                _scope.delivery = outer
                _origin.reset(origin)
                try:
                    if state:
                        _finish(state, phase, started, result)
                except Exception:
                    # Observation must not turn a valid story into a retry or hide its original error.
                    pass

        @wraps(function)
        def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            if parameters and "operation_id" in parameters.parameters:
                operation_id = parameters.bind(*args, **kwargs).arguments.get("operation_id")
                if operation_id:
                    with diagnostic_context(operation_id=operation_id):
                        return observe(*args, **kwargs)
            return observe(*args, **kwargs)
        return wrapped
    return decorate
