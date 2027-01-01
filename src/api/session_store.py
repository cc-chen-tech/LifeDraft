"""GameLoop session store — manages in-memory GameLoop instances per user session."""

import asyncio
from contextlib import ExitStack
import hashlib
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from src.api.services.event_generation_operation import EventGenerationCoordinator
from src.game.game_loop import GameLoop

if TYPE_CHECKING:
    from src.api.services.ending_review import EndingReview
    from src.api.services.save_point_preview import SavePointPreview
    from src.services.life_summary import LifeSummaryJob

logger = logging.getLogger(__name__)

# Session timeout in seconds (4 hours)
# Extended to reduce database restore frequency
SESSION_TIMEOUT = 4 * 60 * 60


class GameLoopSession:
    """Wrapper holding a GameLoop instance with metadata."""

    __slots__ = (
        "game_loop",
        "game_id",
        "user_id",
        "last_access",
        "language",
        "event_generation",
        "life_summary",
        "ending_review",
        "retired",
        "commit_lock",
        "preview",
        "sse_cache",
        "_sse_event_id",
        # ★ Options cache for fast resume
        "_cached_options",
        "_cached_options_key",
        "_is_prefetching_options",
    )

    # Maximum number of SSE story chunks to cache for reconnection
    MAX_SSE_CACHE_SIZE = 500

    def __init__(
        self,
        game_loop: GameLoop,
        game_id: int,
        user_id: Optional[int] = None,
        language: str = "zh",
    ):
        self.game_loop = game_loop
        self.game_id = game_id
        self.user_id = user_id
        self.last_access = time.time()
        self.language = language
        self.event_generation = EventGenerationCoordinator()
        self.life_summary: Optional["LifeSummaryJob"] = None
        self.ending_review: Optional["EndingReview"] = None
        self.retired = False
        self.commit_lock = threading.RLock()
        self.preview: Optional["SavePointPreview"] = None
        # SSE reconnection support: cache story chunks with event IDs
        self.sse_cache: list[str] = []
        self._sse_event_id: int = 0
        # ★ Options cache for fast resume
        self._cached_options: Optional[List[Dict[str, Any]]] = None
        self._cached_options_key: Optional[str] = None  # "week_round" format
        self._is_prefetching_options: bool = False

    def touch(self) -> None:
        """Update last access timestamp."""
        self.last_access = time.time()

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.last_access) > SESSION_TIMEOUT

    # ---- SSE cache methods for reconnection support ----

    def cache_sse_chunk(self, chunk: str) -> int:
        """Cache a story chunk and return its event ID."""
        event_id = self._sse_event_id
        self._sse_event_id += 1
        self.sse_cache.append(chunk)
        # Trim cache if too large (keep tail)
        if len(self.sse_cache) > self.MAX_SSE_CACHE_SIZE:
            trim_count = len(self.sse_cache) - self.MAX_SSE_CACHE_SIZE
            self.sse_cache = self.sse_cache[trim_count:]
        return event_id

    def get_cached_chunks_after(self, last_event_id: int) -> list[tuple[int, str]]:
        """Get cached chunks after the given event ID for replay.
        Returns list of (event_id, chunk) tuples.
        """
        # Calculate how many chunks we have
        total_chunks = self._sse_event_id
        cached_count = len(self.sse_cache)
        # First cached event ID
        first_cached_id = total_chunks - cached_count

        result = []
        start_id = last_event_id + 1
        for event_id in range(start_id, total_chunks):
            cache_index = event_id - first_cached_id
            if 0 <= cache_index < cached_count:
                result.append((event_id, self.sse_cache[cache_index]))
        return result

    def clear_sse_cache(self) -> None:
        """Clear SSE cache after generation complete."""
        self.sse_cache.clear()
        self._sse_event_id = 0

    # ---- Options cache methods for fast resume ----

    def get_cache_key(self, week: int, round_num: int) -> str:
        """Generate cache key for current week/round."""
        return f"{week}_{round_num}"

    def get_cached_options(
        self, week: int, round_num: int, story_content: str = ""
    ) -> Optional[List[Dict[str, Any]]]:
        """Get cached options only if story content matches."""
        if story_content:
            story_hash = hashlib.md5(story_content.encode()).hexdigest()[:16]
            cache_key = f"{self.get_cache_key(week, round_num)}_{story_hash}"
        else:
            cache_key = self.get_cache_key(week, round_num)
        logger.info(
            f"[Options Cache] Checking: requested={cache_key}, cached={self._cached_options_key}, has_data={self._cached_options is not None}"
        )
        if self._cached_options_key == cache_key and self._cached_options:
            logger.info(f"[Options Cache] Hit for week={week}, round={round_num}")
            return self._cached_options
        if self._cached_options_key and self._cached_options:
            logger.info(
                f"[Options Cache] Story content changed, invalidating cache for week={week}, round={round_num}"
            )
        return None

    def set_cached_options(
        self,
        week: int,
        round_num: int,
        options: List[Dict[str, Any]],
        story_content: str = "",
    ) -> None:
        """Cache options for current week/round with story content hash."""
        if story_content:
            story_hash = hashlib.md5(story_content.encode()).hexdigest()[:16]
            cache_key = f"{self.get_cache_key(week, round_num)}_{story_hash}"
        else:
            cache_key = self.get_cache_key(week, round_num)
        self._cached_options_key = cache_key
        self._cached_options = options
        logger.info(
            f"[Options Cache] Stored {len(options)} options for week={week}, round={round_num}"
        )

    def clear_options_cache(self) -> None:
        """Clear options cache (call when choice is made or new round starts)."""
        if self._cached_options:
            logger.info(f"[Options Cache] Cleared (was for {self._cached_options_key})")
        self._cached_options = None
        self._cached_options_key = None

    def is_prefetching_options(self) -> bool:
        """Check if options prefetch is in progress."""
        return self._is_prefetching_options

    def start_prefetching_options(self) -> None:
        """Mark options prefetch as started."""
        self._is_prefetching_options = True
        logger.info("[Options Prefetch] Started")

    def finish_prefetching_options(self) -> None:
        """Mark options prefetch as finished."""
        self._is_prefetching_options = False
        logger.info("[Options Prefetch] Finished")


class SessionStore:
    """
    Thread-safe in-memory store mapping session_key → GameLoopSession.

    Session key format: "user_{user_id}_game_{game_id}" or "anon_game_{game_id}"
    """

    def __init__(self) -> None:
        self._sessions: Dict[str, GameLoopSession] = {}
        self._lock = threading.Lock()
        self._cleanup_interval = 300  # 5 minutes
        self._last_cleanup = time.time()

    # ---- key helpers ----

    @staticmethod
    def make_key(game_id: int, user_id: Optional[int] = None) -> str:
        if user_id is not None:
            return f"user_{user_id}_game_{game_id}"
        return f"anon_game_{game_id}"

    # ---- public API ----

    def allows_delivery(self, session: GameLoopSession, loop: GameLoop) -> bool:
        """A detached receipt reader can outlive both a preview and its dismissal."""
        with self._lock:
            current = self._sessions.get(self.make_key(session.game_id, session.user_id))
            return (
                not session.retired and session.preview is None and session.game_loop is loop
                and (current is None or current is session)
            )

    def has_pending_preview(self, game_id: int, user_id: Optional[int]) -> bool:
        """Receipt-only readers are detached and never get retired by a new preview."""
        with self._lock:
            current = self._sessions.get(self.make_key(game_id, user_id))
            return current is not None and not current.is_expired and current.preview is not None

    def get(
        self, game_id: int, user_id: Optional[int] = None, *, blocking: bool = True,
    ) -> Optional[GameLoopSession]:
        """Get an unexpired session. Nonblocking reads skip unrelated cleanup."""
        if blocking:
            self._maybe_cleanup()
        key = self.make_key(game_id, user_id)
        if not self._lock.acquire(blocking=blocking):
            raise BlockingIOError("session_registry_busy")
        try:
            session = self._sessions.get(key)
            if session is None:
                return None
            if session.is_expired:
                if blocking:
                    self._retire_locked(key)
                elif not self._try_retire_locked(key, session):
                    raise BlockingIOError("session_retirement_busy")
                logger.info(f"Session expired: {key}")
                return None
            session.touch()
            return session
        finally:
            self._lock.release()

    def put(
        self,
        game_id: int,
        game_loop: GameLoop,
        user_id: Optional[int] = None,
        language: str = "zh",
        *,
        preview: Optional["SavePointPreview"] = None,
        only_if_absent: bool = False,
    ) -> GameLoopSession:
        """Create or update a session.

        If session already exists, update the game_loop reference but preserve
        cached data (like options cache) for better performance.
        """
        key = self.make_key(game_id, user_id)
        try:
            game_loop.game_id = game_id
        except AttributeError:
            # Lightweight contract-test doubles may not expose writable attrs.
            pass

        with self._lock:
            existing_session = self._sessions.get(key)
            # A slow cold load must not rebind a newer owner or displace a preview.
            if only_if_absent and existing_session is not None and not existing_session.is_expired:
                return existing_session
            if existing_session is not None and (
                existing_session.is_expired or existing_session.preview is not None or preview is not None
            ):
                self._retire_locked(key)
                existing_session = None
            if isinstance(game_loop, GameLoop):
                game_loop.resume_period_summaries()
            if existing_session is not None:
                # ★ Preserve cache: Update game_loop reference but keep cached options
                with existing_session.commit_lock:
                    if existing_session.game_loop is not game_loop:
                        if isinstance(existing_session.game_loop, GameLoop):
                            existing_session.game_loop.cancel_period_summaries()
                        existing_session.event_generation = EventGenerationCoordinator()
                        existing_session.life_summary = None
                        existing_session.ending_review = None
                    existing_session.game_loop = game_loop
                    existing_session.language = language
                existing_session.touch()
                logger.info(
                    f"Session updated: {key}, "
                    f"preserved_options_cache={existing_session._cached_options_key is not None}"
                )
                return existing_session

            session = GameLoopSession(
                game_loop=game_loop,
                game_id=game_id,
                user_id=user_id,
                language=language,
            )
            session.preview = preview
            self._sessions[key] = session
            logger.info(f"Session created: {key}")
            return session

    def remove(self, game_id: int, user_id: Optional[int] = None) -> bool:
        """Remove a session. Returns True if it existed."""
        key = self.make_key(game_id, user_id)
        with self._lock:
            if key in self._sessions:
                self._retire_locked(key)
                logger.info(f"Session removed: {key}")
                return True
        return False

    async def clear_current(self, game_id: int, user_id: Optional[int]) -> bool:
        """Clear only the requested attachment without stalling unrelated readers."""
        key = self.make_key(game_id, user_id)
        with self._lock:
            owner = self._sessions.get(key)
            if owner is None:
                return False
            # put() replaces the coordinator on rebind, even for A -> B -> A.
            attachment = owner.event_generation

        retry_delay = 0.002
        while True:
            with self._lock:
                if self._sessions.get(key) is not owner or owner.event_generation is not attachment:
                    return False
                if self._try_retire_locked(key, owner):
                    return True
            # Cancelling to_thread cannot stop a worker blocked on a commit lock.
            # Back off outside all locks and recheck the attachment on every wake.
            await asyncio.sleep(retry_delay)
            retry_delay = min(0.032, retry_delay * 2)

    def replace_if_current(
        self, session: GameLoopSession, loop: GameLoop, replacement: GameLoopSession,
    ) -> Optional[GameLoopSession]:
        """Swap a fully loaded branch without exposing a cache miss or copying old caches."""
        key = self.make_key(replacement.game_id, replacement.user_id)
        with self._lock:
            current = self._sessions.get(key)
            if current is None or current.is_expired or current.retired:
                return None
            # put() may already have rebound the same wrapper to a newer loop.
            if current is not session or current.game_loop is not loop or current.preview is not None:
                return current
            self._retire_locked(key)
            self._sessions[key] = replacement
            return replacement

    def remove_if_current(self, session: GameLoopSession, game_loop: GameLoop) -> None:
        """Discard a stale owner without evicting a concurrent reload, even when put reused the wrapper."""
        key = self.make_key(session.game_id, session.user_id)
        with self._lock:
            if self._sessions.get(key) is session and session.game_loop is game_loop:
                self._retire_locked(key)

    def remove_game_sessions(self, game_id: int) -> int:
        """Invalidate every in-process owner session for one restored game."""

        with self._lock:
            keys = [
                key
                for key, session in self._sessions.items()
                if session.game_id == game_id
            ]
            for key in keys:
                self._retire_locked(key)
                logger.info(f"Session removed after game restore: {key}")
            return len(keys)

    def get_user_sessions(self, user_id: int) -> list[GameLoopSession]:
        """List all active sessions for a user."""
        prefix = f"user_{user_id}_game_"
        with self._lock:
            return [
                s
                for k, s in self._sessions.items()
                if k.startswith(prefix) and not s.is_expired
            ]

    def get_game_sessions(self, game_id: int) -> list[GameLoopSession]:
        """Return active in-process sessions for one game without restoring it."""

        with self._lock:
            return [
                session
                for session in self._sessions.values()
                if session.game_id == game_id and session.preview is None and not session.is_expired
            ]

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values() if not s.is_expired)

    # ---- internal ----

    def _try_retire_locked(self, key: str, owner: GameLoopSession) -> bool:
        # Same order as _retire_locked. Never wait while holding the registry.
        with ExitStack() as held:
            for lock in (owner.commit_lock, getattr(owner.game_loop, "_period_commit_lock", None)):
                if lock is not None:
                    if not lock.acquire(blocking=False):
                        return False
                    held.callback(lock.release)
            self._retire_locked(key)
            return True

    def _retire_locked(self, key: str) -> None:
        # A worker can hold the old wrapper after logout, restore or eviction.
        with self._sessions[key].commit_lock:
            session = self._sessions.pop(key)
            session.retired = True
            if isinstance(session.game_loop, GameLoop):
                session.game_loop.cancel_period_summaries()

    def _maybe_cleanup(self) -> None:
        """Periodically remove expired sessions."""
        now = time.time()
        if now - self._last_cleanup < self._cleanup_interval:
            return
        self._last_cleanup = now
        with self._lock:
            expired = [k for k, s in self._sessions.items() if s.is_expired]
            for k in expired:
                self._retire_locked(k)
            if expired:
                logger.info(f"Cleaned up {len(expired)} expired sessions")


# Global singleton
session_store = SessionStore()
