"""In-process first-audio wakeups. The committed job remains authoritative."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from threading import Lock
from typing import Iterator

_lock = Lock()
_listeners: dict[tuple[int, int], dict[asyncio.Event, asyncio.AbstractEventLoop]] = {}


@contextmanager
def watch_first_audio(user_id: int, job_id: int) -> Iterator[asyncio.Event]:
    """Subscribe before reading so a commit during the query cannot be missed."""
    key = (user_id, job_id)
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    with _lock:
        _listeners.setdefault(key, {})[ready] = loop
    try:
        yield ready
    finally:
        with _lock:
            del _listeners[key][ready]
            if not _listeners[key]:
                del _listeners[key]


def signal_first_audio(user_id: int, job_id: int) -> None:
    """Called by the synchronous worker after commit, never from a DB transaction."""
    with _lock:
        listeners = list(_listeners.get((user_id, job_id), {}).items())
    for ready, loop in listeners:
        try:
            loop.call_soon_threadsafe(ready.set)
        except RuntimeError:
            # A disconnected reader may have closed its event loop.
            continue
