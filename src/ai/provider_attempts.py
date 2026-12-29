"""Bound retries, queueing and HTTP timeouts for one text completion."""

from __future__ import annotations

import math
import ssl
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, TypeVar

import httpx
import openai
from typing_extensions import ParamSpec

# OpenAI 2 uses HTTPX, 3 uses HTTPX2. The SDK's response requires its
# matching public byte-stream interface before it can parse any events.
if TYPE_CHECKING or issubclass(openai.DefaultHttpxClient, httpx.Client):
    import httpcore
    from httpx import SyncByteStream, TimeoutException as HTTPTimeout
else:
    import httpcore2 as httpcore
    from httpx2 import SyncByteStream, TimeoutException as HTTPTimeout

from src.ai.budgets import (
    CallCategory,
    GenerationBudgetError,
    GenerationCallTracker,
    GenerationDeadlineExceeded,
)


# The client already owns backoff, model changes and token negotiation.
# A caller may ask for better content, but cannot restart a failed transport.
PROVIDER_STOP_ERRORS = (openai.APIError, HTTPTimeout, TimeoutError, GenerationBudgetError)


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
    is_current: Optional[Callable[[], bool]] = field(default=None, repr=False)


_P = ParamSpec("_P")
_T = TypeVar("_T")
_auxiliary: ContextVar[Optional["AuxiliaryBudget"]] = ContextVar(
    "generation_auxiliary_budget", default=None
)


@dataclass
class AuxiliaryBudget:
    """One narrative deadline. A helper's existing attempt limit includes transport retries."""

    tracker: GenerationCallTracker
    limit: Optional[int] = None
    sent: int = 0
    deadline: Optional[float] = None

    @classmethod
    def optional(cls, tracker: GenerationCallTracker, limit: int) -> "AuxiliaryBudget":
        # Unrequested enrichment runs before the core task. Reserve at least
        # 90% of the remaining window for the story. All retries share this cutoff.
        now = time.monotonic()
        remaining = tracker.remaining_seconds
        seconds = min(6.0, remaining / 10) if remaining is not None else 6.0
        return cls(tracker, limit=limit, deadline=now + seconds)

    @contextmanager
    def active(self) -> Iterator[None]:
        token = _auxiliary.set(self)
        try:
            yield
        finally:
            _auxiliary.reset(token)

    @staticmethod
    def current_tracker() -> Optional[GenerationCallTracker]:
        scope = _auxiliary.get()
        return scope.tracker if scope is not None else None

    @staticmethod
    def auxiliary(attempts: ProviderAttempts) -> Optional["AuxiliaryBudget"]:
        """Clamp an inner retry wrapper without granting new attempts on each correction."""
        scope = _auxiliary.get()
        if scope is None or scope.limit is None:
            return None
        ceiling = attempts.sent + scope.limit - scope.sent
        attempts.limit = min(attempts.limit, ceiling) if attempts.limit is not None else ceiling
        return scope


def bind_choice_auxiliary(
    work: Callable[_P, _T], limit: int, *, tracker: Optional[GenerationCallTracker] = None,
    optional: bool = False,
) -> Callable[_P, _T]:
    """Bind once outside the correction loop, including explicitly awaited child threads."""
    tracker = tracker or AuxiliaryBudget.current_tracker()
    if tracker is None:
        return work
    scope = AuxiliaryBudget.optional(tracker, limit) if optional else AuxiliaryBudget(tracker, limit=limit)

    def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        with scope.active():
            return work(*args, **kwargs)

    return run


class ProviderBackoffTimeout(TimeoutError):
    """The provider's requested retry delay cannot fit in the whole operation."""


@dataclass(frozen=True)
class _OperationDeadline:
    at: float
    backoff_refused: bool = False


_operation_deadline: ContextVar[Optional[_OperationDeadline]] = ContextVar(
    "provider_operation_deadline", default=None
)


def _check_operation_deadline() -> Optional[float]:
    active = _operation_deadline.get()
    if active is None:
        return None
    if active.backoff_refused:
        raise ProviderBackoffTimeout("Provider retry exceeds operation deadline")
    if time.monotonic() >= active.at:
        raise TimeoutError("AI provider deadline exceeded")
    return active.at


@contextmanager
def provider_deadline(deadline: float) -> Iterator[None]:
    """Share a monotonic cutoff without replacing each call's retry policy."""
    parent = _check_operation_deadline()
    if parent is not None:
        deadline = min(deadline, parent)
    token = _operation_deadline.set(_OperationDeadline(deadline))
    try:
        _check_operation_deadline()
        yield
        # An optional stage can catch a timeout and return a local fallback.
        _check_operation_deadline()
    finally:
        _operation_deadline.reset(token)


@dataclass
class ProviderWindow:
    tracker: Optional[GenerationCallTracker]
    deadline: Optional[float]
    allow_redirect: bool = False
    rejected: Optional[Exception] = field(default=None, init=False)
    dispatched: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        outer = _check_operation_deadline()
        if outer is not None:
            self.deadline = outer if self.deadline is None else min(self.deadline, outer)
            self.allow_redirect = False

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
            active = _operation_deadline.get()
            if active is not None and time.monotonic() + delay >= active.at:
                # Keep this refusal visible even when an optional stage fills
                # locally. Shorter per-call limits do not end the operation.
                _operation_deadline.set(_OperationDeadline(active.at, backoff_refused=True))
                raise ProviderBackoffTimeout("Provider retry exceeds operation deadline")
            raise self._expired()
        time.sleep(delay)

    @contextmanager
    def slot(
        self,
        semaphore: threading.Semaphore,
        category: Optional[CallCategory],
    ) -> Iterator[None]:
        if self.tracker is not None and category is not None:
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


def _network_timeout(timeout: Optional[float]) -> Optional[float]:
    # CONNECT and TLS can each spend part of the same request allowance.
    window = _active_window.get()
    return window.timeout(timeout) if window is not None else timeout


class _DeadlineConnection(httpcore.NetworkStream):
    """A pooled connection has no owner between operations. Never store a request's deadline on it."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self.stream = stream

    def read(self, max_bytes: int, timeout: Optional[float] = None) -> bytes:
        # HTTP/1.1 otherwise reuses the same idle timeout for every partial
        # header, chunk boundary or keepalive, before HTTPX can emit a byte.
        return self.stream.read(max_bytes, timeout=_network_timeout(timeout))

    def write(self, buffer: bytes, timeout: Optional[float] = None) -> None:
        window = _active_window.get()
        if window is None or window.remaining() is None:
            self.stream.write(buffer, timeout=timeout)
            return
        # httpcore repeats the same timeout on partial socket writes. Refresh
        # it between TLS-sized blocks without bypassing the proxy/TLS stream.
        block = 16 * 1024
        for start in range(0, len(buffer), block):
            self.stream.write(buffer[start:start + block], timeout=window.timeout(timeout))

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> httpcore.NetworkStream:
        return _DeadlineConnection(
            self.stream.start_tls(ssl_context, server_hostname, _network_timeout(timeout))
        )

    def get_extra_info(self, info: str) -> Any:
        return self.stream.get_extra_info(info)

    def close(self) -> None:
        self.stream.close()


class _DeadlineBackend(httpcore.SyncBackend):
    def connect_tcp(self, *args: Any, **kwargs: Any) -> httpcore.NetworkStream:
        return _DeadlineConnection(super().connect_tcp(*args, **kwargs))


def provider_http_client() -> openai.DefaultHttpxClient:
    client = _ProviderHttpClient(
        follow_redirects=False,
        event_hooks={"request": [check_dispatch_time], "response": [bound_response_time]},
    )
    # HTTPX does not expose network_backend. Configure only this new client's
    # unused pools, retaining the SDK's connection limits, proxies and TLS settings.
    for transport in (client._transport, *client._mounts.values()):
        pool = getattr(transport, "_pool", None)
        if isinstance(pool, httpcore.ConnectionPool):
            pool._network_backend = _DeadlineBackend()
    return client


class _DeadlineStream(SyncByteStream):
    def __init__(self, stream: SyncByteStream, window: ProviderWindow) -> None:
        self.stream = stream
        self.window = window

    def __iter__(self) -> Iterator[bytes]:
        chunks = iter(self.stream)
        while True:
            self.window.remaining()
            # SDK streams can be read after sending() returns, even on a new
            # thread. Never leak the active window into a subscriber callback.
            token = _active_window.set(self.window)
            try:
                raw = next(chunks)
            except StopIteration:
                return
            except HTTPTimeout:
                self.window.remaining()
                raise
            finally:
                _active_window.reset(token)
            self.window.remaining()
            yield raw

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
