"""Bounded, process-local staging for unchosen daily illustrations."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple, Optional

from src.ai.image_exceptions import ContentInspectionError, ImageProviderError
from src.observability.diagnostics import emit_diagnostic
from src.observability.request_context import bind_current_context
from src.services.image.scene_references import ReferenceSnapshot


class RenderedScene(NamedTuple):
    data: bytes
    description: str
    prompt: str
    references: list[int]


@dataclass(frozen=True)
class DailyScene:
    game_id: int
    day_index: int
    story_date: str
    story_text: str
    character_settings: dict[str, Any]
    player_name: str

    def key(self) -> str:
        payload = json.dumps(vars(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class PreparedScene:
    portrait_id: Optional[int]
    # A rejected prompt must reach the normal review handler without another call.
    rendered: Optional[RenderedScene]
    quality_failure: Optional[str] = None
    references: Optional[ReferenceSnapshot] = None


class ScenePrefetch:
    """Never publish speculative files or reserve a real round in the gallery."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Future[Optional[PreparedScene]]]] = {}

    def _expire(self) -> None:
        cutoff = time.monotonic() - 1800
        for key, (created, future) in list(self._entries.items()):
            if future.done() and (created < cutoff or future.cancelled()):
                del self._entries[key]

    def submit(
        self,
        scene: DailyScene,
        pool: ThreadPoolExecutor,
        render: Callable[[], Optional[PreparedScene]],
    ) -> None:
        def run() -> Optional[PreparedScene]:
            try:
                return render()
            except Exception as error:
                emit_diagnostic(
                    "prefetch_postprocess",
                    phase="image_generation",
                    outcome="failed",
                    error=error,
                    game_id=scene.game_id,
                )
                return None

        key = scene.key()
        with self._lock:
            self._expire()
            if key in self._entries:
                return
            # Reserve most image workers for foreground requests.
            if sum(not f.done() for _, f in self._entries.values()) >= 2:
                return
            if len(self._entries) >= 24:
                oldest = next(k for k, (_, f) in self._entries.items() if f.done())
                del self._entries[oldest]
            self._entries[key] = (time.monotonic(), pool.submit(bind_current_context(run)))

    def take(
        self,
        scene: DailyScene,
        current_portrait: Callable[[], Optional[int]],
        matches: Optional[Callable[[ReferenceSnapshot], bool]] = None,
    ) -> Optional[RenderedScene]:
        with self._lock:
            self._expire()
            entry = self._entries.pop(scene.key(), None)
        if entry is None:
            return None
        future = entry[1]
        # Both jobs use the same pool. Claim work still queued instead of
        # waiting for a free worker, and join only a render already underway.
        if future.cancel():
            return None
        try:
            result = future.result()
        except CancelledError:
            return None
        if result is None or result.portrait_id != current_portrait():
            return None
        if result.references and (matches is None or not matches(result.references)):
            return None
        if result.quality_failure:
            raise ImageProviderError(
                code="image_quality_rejected", category="invalid_response",
                public_message=result.quality_failure, retryable=True,
            )
        if result.rendered is None:
            raise ContentInspectionError("场景插画未通过内容审核，请调整场景描述或更换参考图。")
        return result.rendered


scene_prefetch = ScenePrefetch()
