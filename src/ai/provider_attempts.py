"""Bound retries, queueing and HTTP timeouts for one text completion."""

from __future__ import annotations

import math
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Iterator, Optional

import httpx
import openai

# OpenAI 2 uses HTTPX, 3 uses HTTPX2. The SDK's response requires its
# matching public byte-stream interface before it can parse any events.
if TYPE_CHECKING or issubclass(openai.DefaultHttpxClient, httpx.Client):
    from httpx import SyncByteStream, TimeoutException as HTTPTimeout
else:
    from httpx2 import SyncByteStream, TimeoutException as HTTPTimeout

from src.ai.budgets import (
    CallCategory,
    GenerationCallTracker,
    GenerationDeadlineExceeded,
)


def _retry_after(error: openai.APIStatusError) -> Optional[float]:
    headers = error.response.headers
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = headers.get(name)
        if not value:
            continue
        try:
            delay = float(value) * scale
        except ValueError:
            if name != "retry-after":
                continue
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
        if math.isfinite(delay) and delay > 0:
            return delay
    return None


def retry_delay(error: BaseException, index: int) -> Optional[float]:
    """Only retry transport setup, before a response can be shown to a reader."""
    if isinstance(error, openai.APIStatusError):
        if error.response.headers.get("x-should-retry") == "false":
            return None
        if error.status_code not in (408, 409, 429) and error.status_code < 500:
            return None
        delay = _retry_after(error)
        if delay is not None:
            return delay
    elif not isinstance(error, openai.APIConnectionError):
        return None
    return math.ldexp(0.5, min(index, 4))


@dataclass
class ProviderAttempts:
    """The outer retry wrapper, model switches and HTTP retries share this count."""

    model: str
    limit: Optional[int] = None
    sent: int = 0
    fallback_from: Optional[str] = None
    category: Optional[CallCategory] = None
    started_at: float = field(default_factory=time.monotonic)
    published: bool = False


@dataclass
class ProviderWindow:
    tracker: Optional[GenerationCallTracker]
    deadline: Optional[float]
    allow_redirect: bool = False
    rejected: Optional[Exception] = field(default=None, init=False)
    dispatched: bool = field(default=False, init=False)

    def remaining(self) -> Optional[float]:
        remaining = self.tracker.remaining_seconds if self.tracker else None
        if remaining is not None and remaining <= 0:
            raise GenerationDeadlineExceeded("Narrative deadline exceeded")
        if self.deadline is not None:
            explicit = self.deadline - time.monotonic()
            if explicit <= 0:
                raise TimeoutError("AI provider deadline exceeded")
            remaining = explicit if remaining is None else min(explicit, remaining)
        return remaining

    def timeout(self, maximum: Optional[float]) -> Optional[float]:
        remaining = self.remaining()
        if remaining is None:
            return maximum
        if maximum is None:
            return remaining
        return min(maximum, remaining)

    def _expired(self) -> Exception:
        if self.tracker is not None:
            remaining = self.tracker.remaining_seconds
            if remaining is not None and (
                self.deadline is None or remaining <= self.deadline - time.monotonic()
            ):
                return GenerationDeadlineExceeded("Narrative deadline exceeded")
        return TimeoutError("AI provider deadline exceeded")

    def backoff(self, delay: float) -> None:
        remaining = self.remaining()
        if remaining is not None and delay >= remaining:
            raise self._expired()
        time.sleep(delay)

    @contextmanager
    def slot(
        self,
        semaphore: threading.Semaphore,
        category: CallCategory,
    ) -> Iterator[None]:
        if self.tracker is not None:
            self.tracker.assert_available(category)
        remaining = self.remaining()
        if not semaphore.acquire(timeout=remaining):
            raise self._expired()
        try:
            self.remaining()
            yield
        finally:
            semaphore.release()

    @contextmanager
    def sending(self) -> Iterator[None]:
        self.dispatched = False
        token = _active_window.set(self)
        try:
            yield
        except (ValueError, TypeError) as error:
            # JSON and UTF-8 encoding happen inside the SDK before HTTPX sends
            # the request. Never undo a real send for a response parsing error.
            if not self.dispatched:
                self.rejected = error
            raise
        finally:
            _active_window.reset(token)


_active_window: ContextVar[Optional[ProviderWindow]] = ContextVar("provider_window", default=None)


class _ProviderHttpClient(openai.DefaultHttpxClient):
    """Allow one same-origin alias only for helpers without a request budget."""

    def send(self, request: Any, **kwargs: Any) -> Any:
        kwargs["follow_redirects"] = False
        response = super().send(request, **kwargs)
        window = _active_window.get()
        if response.status_code != 307 or window is None or not window.allow_redirect:
            return response
        # HTTPX has already resolved Location and prepared the POST for us.
        replay = response.next_request
        if replay is None or replay.url.userinfo:
            return response
        source, target = request.url, replay.url
        if (source.scheme, source.raw_host, source.port) != (target.scheme, target.raw_host, target.port):
            return response
        response.close()
        return super().send(replay, **kwargs)


def check_dispatch_time(request: Any) -> None:
    """Encoding large prompts can consume the last milliseconds in the queue."""
    window = _active_window.get()
    if window is None:
        return
    try:
        remaining = window.remaining()
    except (GenerationDeadlineExceeded, TimeoutError) as expired:
        window.rejected = expired
        raise
    if remaining is not None:
        _cap_phase_timeouts(request, remaining)
    window.dispatched = True


def _cap_phase_timeouts(request: Any, remaining: float) -> None:
    timeouts = request.extensions.get("timeout", {})
    for phase, timeout in timeouts.items():
        if timeout is None or timeout > remaining:
            timeouts[phase] = remaining


def provider_http_client() -> openai.DefaultHttpxClient:
    return _ProviderHttpClient(
        follow_redirects=False,
        event_hooks={"request": [check_dispatch_time], "response": [bound_response_time]},
    )


class _DeadlineStream(SyncByteStream):
    def __init__(self, stream: SyncByteStream, window: ProviderWindow) -> None:
        self.stream = stream
        self.window = window

    def __iter__(self) -> Iterator[bytes]:
        try:
            self.window.remaining()
            for raw in self.stream:
                self.window.remaining()
                yield raw
                self.window.remaining()
        except HTTPTimeout:
            # The SDK exposes native read timeouts after a stream has opened.
            self.window.remaining()
            raise

    def close(self) -> None:
        self.stream.close()


def bound_response_time(response: Any) -> None:
    """Check bytes before SDK parsing. SSE keepalives reset socket timeouts
    but never yield a completion chunk to application code.
    """
    window = _active_window.get()
    if window is None:
        return
    remaining = window.remaining()
    if remaining is not None:
        # HTTPX starts a new idle timeout when reading a response body. Waiting
        # for headers already spent part of the same request allowance.
        _cap_phase_timeouts(response.request, remaining)
        response.stream = _DeadlineStream(response.stream, window)
