"""Structured, privacy-safe telemetry for provider model calls.

The model logger emits one JSON object per completed provider attempt.  The
event deliberately contains metadata only: prompts, responses, credentials,
and user-authored story content must never cross this boundary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from logging import Handler, LogRecord
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, TextIO, Union

from .story_delivery import observe_model


@dataclass(frozen=True)
class ModelCallContext:
    """Stable identifiers and provider metadata for one attempt."""

    request_id: str
    operation_id: Optional[str]
    feature: str
    operation: str
    phase: str
    provider: str
    model: str
    attempt: int = 1
    retry_index: int = 0
    fallback_from: Optional[str] = None


@dataclass(frozen=True)
class ModelCallEvent:
    """JSON-safe terminal event for one provider attempt."""

    schema_version: int
    event: str
    timestamp: str
    request_id: str
    operation_id: Optional[str]
    feature: str
    operation: str
    phase: str
    provider: str
    model: str
    attempt: int
    retry_index: int
    fallback_from: Optional[str]
    outcome: str
    error_kind: Optional[str]
    http_status: Optional[int]
    duration_ms: float
    streamed: bool
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    total_tokens: Optional[int]
    token_usage: Optional[Dict[str, int]]
    finish_reason: Optional[str]
    output_size: Optional[int]
    error_message: Optional[str]

    max_tokens: Optional[int] = None
    continuation_index: Optional[int] = None
    user_id: Optional[int] = None
    game_id: Optional[int] = None
    job_id: Optional[int] = None
    job_type: Optional[str] = None
    segment_index: Optional[int] = None
    attempt_id: Optional[str] = None
    provider_code: Optional[str] = None
    provider_trace_id: Optional[str] = None
    retryable: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _status_code(error: BaseException) -> Optional[int]:
    value = getattr(error, "status_code", None)
    if value is None:
        response = getattr(error, "response", None)
        value = getattr(response, "status_code", None)
    return int(value) if isinstance(value, (int, float)) else None


def _classify_single_model_error(error: BaseException) -> str:
    """Map provider and application errors to a stable low-cardinality kind."""

    if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
        return "cancelled"

    budget_error_type: Any = ()
    try:
        from src.ai.budgets import GenerationBudgetError
        budget_error_type = GenerationBudgetError
    except ImportError:  # pragma: no cover - keeps the helper importable in isolation
        pass
    if budget_error_type and isinstance(error, budget_error_type):
        return "budget_exceeded"

    # A confirmed MiniMax business rejection can be wrapped as HTTP 503.
    if getattr(error, "category", None) == "capacity" and (
        getattr(error, "code", None) == "minimax_2056"
        or getattr(error, "provider_code", None) == "2056"
    ):
        return "provider_capacity"

    status_code = _status_code(error)
    if status_code == 429:
        return "rate_limit"
    if status_code is not None and status_code >= 500:
        return "provider_5xx"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    message = str(error).lower()
    if "api key" in message or "api_key" in message:
        return "unknown"
    if isinstance(error, ValueError):
        return "invalid_output"

    error_name = type(error).__name__.lower()
    if "contentinspection" in error_name or "invalidresponse" in error_name:
        return "invalid_output"

    category = str(getattr(error, "category", "")).lower()
    if category == "truncated":
        return "truncated"
    if category == "timeout":
        return "timeout"
    if category == "rate_limit":
        return "rate_limit"
    if category in {"upstream", "capacity"}:
        return "provider_5xx"
    if category in {"invalid_response", "invalid_output"}:
        return "invalid_output"

    if any(
        marker in message
        for marker in (
            "invalid audio",
            "no audio",
            "empty output",
            "did not include",
            "invalid response",
        )
    ):
        return "invalid_output"

    if "timeout" in error_name:
        return "timeout"
    if "cancel" in error_name:
        return "cancelled"
    if "ratelimit" in error_name or "rate_limit" in error_name:
        return "rate_limit"
    return "unknown"


def classify_model_error(error: BaseException) -> str:
    """Keep the first actionable classification across a bounded cause chain."""
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        kind = _classify_single_model_error(current)
        if kind != "unknown":
            return kind
        current = current.__cause__ or current.__context__
    return "unknown"


def sanitize_error_message(error: BaseException) -> str:
    """Return a bounded diagnostic message without credentials or payload text.

    Provider exception messages are not trusted: even after credential
    redaction, an upstream error may echo request content.  Keep the detailed
    text available to local debugging only and use the exception type as the
    production-safe message.
    """

    _ = str(error)  # Intentionally do not persist untrusted provider text.
    status_code = _status_code(error)
    suffix = f" status={status_code}" if status_code is not None else ""
    return f"{type(error).__name__}{suffix}"[:240]


def retry_feedback_message(error: BaseException) -> str:
    """Return bounded, redacted detail for internal retry feedback.

    Retry prompts and raised application errors still need actionable provider
    detail.  This is deliberately separate from ``sanitize_error_message``:
    terminal telemetry must remain type/status-only, while retry behavior must
    preserve stable provider diagnostics without carrying credentials or large
    payloads.
    """

    message = str(error).strip() or type(error).__name__
    message = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", message)
    message = re.sub(
        r"(?i)(api[_-]?key|authorization|token|secret)\s*[=:]\s*\S+",
        r"\1=[redacted]",
        message,
    )
    message = re.sub(r"\bsk-[A-Za-z0-9_-]+\b", "[redacted]", message)
    return " ".join(message.split())[:240]


def _usage_value(usage: Any, name: str) -> Optional[int]:
    value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
    # Never turn boolean, fractional or nonfinite values into reported usage.
    return value if type(value) is int and value >= 0 else None


_SPLIT = ("prompt_tokens", "completion_tokens")
_CACHE = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens")


def _token_usage(usage: Any) -> Optional[Dict[str, int]]:
    if usage is None:
        return None
    values = {
        name: _usage_value(usage, name)
        for name in (*_SPLIT, "total_tokens", *_CACHE)
    }
    return {name: value for name, value in values.items() if value is not None}


def _consistent(counts: Mapping[str, int], total_key: str, parts: tuple[str, str]) -> bool:
    total = counts.get(total_key)
    if total is None:
        return True
    values = [counts[key] for key in parts if key in counts]
    if len(values) == 2:
        return sum(values) == total
    # Without a prompt count, the reported cache components still give a
    # lower bound. Never use that bound as a reported prompt or total.
    lower = sum(values)
    if total_key == "total_tokens" and "prompt_tokens" not in counts:
        lower += sum(counts.get(key, 0) for key in _CACHE)
    return lower <= total


def _receipt_rank(counts: Mapping[str, int]) -> tuple[bool, int, int]:
    return "total_tokens" in counts, sum(key in counts for key in _SPLIT), len(counts)


@dataclass
class _UsageFloor:
    """Retain evidence against an impossible total, never reconstruct a charge."""

    paired: int = 0
    left: int = 0
    right: int = 0

    def observe(self, left: Optional[int], right: Optional[int]) -> int:
        if left is not None and right is not None:
            # Keep complete splits paired. Both 8+3 and 7+4 can support 11.
            self.paired = max(self.paired, left + right)
        else:
            # Later partial updates must not erase earlier nonzero evidence.
            self.left = max(self.left, left or 0)
            self.right = max(self.right, right or 0)
        return max(self.paired, self.left + self.right)


@dataclass
class ProviderUsage:
    """One physical request. Stream usage frames are reports, not token deltas."""

    counts: Optional[Dict[str, int]] = None
    _seen: Dict[str, int] = field(default_factory=dict)
    _ambiguous: set[str] = field(default_factory=set)
    _tokens: _UsageFloor = field(default_factory=_UsageFloor)
    _cache: _UsageFloor = field(default_factory=_UsageFloor)

    def record(self, usage: Any) -> None:
        if usage is None or "total_tokens" in self._ambiguous:
            return
        frame = _token_usage(usage) or {}
        self._ambiguous.update(
            key for key, value in frame.items() if key in self._seen and self._seen[key] != value
        )
        self._seen.update(frame)
        floor = self._tokens.observe(frame.get("prompt_tokens"), frame.get("completion_tokens"))
        cache = self._cache.observe(frame.get("prompt_cache_hit_tokens"), frame.get("prompt_cache_miss_tokens"))
        if "prompt_tokens" not in self._seen:
            floor += cache
        total = self._seen.get("total_tokens")
        if (
            "total_tokens" in self._ambiguous
            or not _consistent(self._seen, "total_tokens", _SPLIT)
            or (total is not None and total < floor)
        ):
            # A later frame cannot resolve contradictory totals.
            self._ambiguous.add("total_tokens")
            self.counts = {}
            return
        # An inconsistent cache split cannot erase a reliable total or make
        # the receipt billable. Missing parts are never inferred by subtraction.
        if self._ambiguous.intersection(_SPLIT):
            self._ambiguous.update(_SPLIT)
        if self._ambiguous or not _consistent(self._seen, "prompt_tokens", _CACHE):
            self._ambiguous.update(_CACHE)
        for key in self._ambiguous:
            frame.pop(key, None)
            if self.counts is not None:
                self.counts.pop(key, None)
        # Prefer a reported total, then the most complete single receipt. Never
        # assemble a billable split by combining independent partial frames.
        if self.counts is None or _receipt_rank(frame) > _receipt_rank(self.counts):
            self.counts = frame


def _reported_error_usage(error: BaseException) -> Optional[Dict[str, int]]:
    """The SDK raises before creating a completion on non-2xx responses."""
    from openai import APIStatusError

    if not isinstance(error, APIStatusError) or not 400 <= error.status_code < 600:
        return None
    response = error.response
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    is_json = media == "application/json" or (media.startswith("application/") and media.endswith("+json"))
    if not response.is_stream_consumed or not is_json:
        return None

    def unique_fields(pairs: list[tuple[str, Any]]) -> Dict[str, Any]:
        # A duplicate usage object or counter can shadow a nonzero amount.
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("ambiguous usage")
        return result

    # Never read from the network or inspect free-form messages for usage.
    try:
        body = response.json(object_pairs_hook=unique_fields)
    except (ValueError, RuntimeError):
        return None
    raw = body.get("usage") if isinstance(body, dict) else None
    receipt = ProviderUsage()
    if isinstance(raw, dict):
        receipt.record(raw)
    return receipt.counts or None


def _json_safe_event(event: ModelCallEvent) -> Dict[str, Any]:
    # Round only for stable human inspection; preserve sub-millisecond values as
    # zero rather than emitting a negative duration from a clock adjustment.
    payload = event.to_dict()
    payload["duration_ms"] = max(0.0, round(float(payload["duration_ms"]), 2))
    json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return payload


def emit_model_call(
    context: ModelCallContext,
    outcome: str,
    started_at: float,
    *,
    error: Optional[BaseException] = None,
    usage: Any = None,
    streamed: bool = False,
    finish_reason: Optional[str] = None,
    output_size: Optional[int] = None,
    max_tokens: Optional[int] = None,
    continuation_index: Optional[int] = None,
    budget_category: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Emit and return one terminal event for a provider attempt."""

    # Both raw streams and completions expose the SDK's untrusted finish_reason.
    # Restrict only the logged value, never mutate the response or the caller's error.
    if context.provider == "openai-compatible" and finish_reason not in (
        None, "stop", "length", "content_filter", "tool_calls", "function_call",
    ):
        finish_reason = "unknown"
    if (
        usage is None and error is not None
        and context.phase == "provider" and context.provider == "openai-compatible"
    ):
        usage = _reported_error_usage(error)
    status_code = _status_code(error) if error is not None else None
    event = ModelCallEvent(
        schema_version=1,
        event="model_call",
        timestamp=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        request_id=context.request_id,
        operation_id=context.operation_id,
        feature=context.feature,
        operation=context.operation,
        phase=context.phase,
        provider=context.provider,
        model=context.model,
        attempt=context.attempt,
        retry_index=context.retry_index,
        fallback_from=context.fallback_from,
        outcome=outcome,
        error_kind=classify_model_error(error) if error is not None else None,
        http_status=status_code,
        duration_ms=(time.monotonic() - started_at) * 1000,
        streamed=streamed,
        prompt_tokens=_usage_value(usage, "prompt_tokens") if usage is not None else None,
        completion_tokens=(
            _usage_value(usage, "completion_tokens") if usage is not None else None
        ),
        total_tokens=_usage_value(usage, "total_tokens") if usage is not None else None,
        token_usage=_token_usage(usage),
        finish_reason=finish_reason,
        output_size=output_size,
        max_tokens=max_tokens,
        continuation_index=continuation_index,
        error_message=sanitize_error_message(error) if error is not None else None,
    )
    payload = _json_safe_event(event)
    if budget_category is not None:
        payload["budget_category"] = budget_category
    from .diagnostics import context_metadata, exception_metadata
    observe_model(payload)
    identity = context_metadata()
    for key in ("user_id", "game_id", "job_id", "job_type", "segment_index", "attempt_id"):
        payload[key] = identity.get(key)
    details = exception_metadata(error)
    for key in ("provider_code", "provider_trace_id", "retryable", "http_status"):
        if key in details:
            payload[key] = details[key]
    (logger or logging.getLogger("model")).info(
        "model_call",
        extra={"model_event": payload},
    )
    return payload


class _JsonLineFormatter(logging.Formatter):
    def format(self, record: LogRecord) -> str:
        payload = getattr(record, "model_event", None)
        if payload is None:
            payload = {"event": record.getMessage()}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_model_logging(stream: Optional[TextIO] = None, *, log_file: Optional[Union[str, Path]] = None) -> logging.Logger:
    """Configure the dedicated model logger exactly once for JSONL output."""

    logger = logging.getLogger("model")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler: Optional[Handler] = next(
        (
            item
            for item in logger.handlers
            if getattr(item, "_model_json_handler", False)
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler(stream or sys.stdout)
        handler._model_json_handler = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    elif stream is not None and getattr(handler, "stream", None) is not stream:
        handler.setStream(stream)  # type: ignore[attr-defined]
    handler.setFormatter(_JsonLineFormatter())
    if log_file is not None:
        path = Path(log_file).resolve()
        if not any(isinstance(item, RotatingFileHandler) and item.baseFilename == str(path) for item in logger.handlers):
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
            file_handler.setFormatter(_JsonLineFormatter())
            logger.addHandler(file_handler)
    return logger
