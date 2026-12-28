"""MiniMax story text-to-speech provider."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess  # nosec B404 - fixed ffmpeg argv, shell execution is disabled
import tarfile
import tempfile
import time
from collections import deque
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Condition
from typing import Any, Dict, Mapping, Optional, cast
from urllib.parse import urlparse

import httpx
import mutagen
from mutagen.mp3 import MP3
from mutagen.wave import WAVE

from src.database.models import VOICE_ASSET_VERSION
from src.observability.model_telemetry import ModelCallContext, emit_model_call
from src.observability.request_context import current_request_context
from src.services import minimax_word_cues, narration_pauses, story_voice_design
from src.observability.diagnostics import emit_diagnostic
from src.services.narration_controls import apply_controls, audio_key, effective_controls
from src.services.minimax_config import MiniMaxConfig, build_minimax_config
from src.services.minimax_voice_catalog import LEGACY_VOICE_ALIASES, is_supported_voice
from src.services.story_tts_provider import (
    GeneratedSpeech,
    ParagraphCue,
    ProgressCallback,
    StoryTTSProviderMetadata,
    TTSProviderUnavailableError,
    TTSSynthesisCancelled,
    WordCues,
    build_deterministic_wav,
)

MINIMAX_NATIVE_EMOTIONS = frozenset(
    {"happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "whipser"}
)


@dataclass(frozen=True)
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class SynthesisBundle:
    audio_bytes: bytes
    subtitle_text: Optional[str] = None


class MiniMaxWebSocketTTSClient:
    """Small boundary for MiniMax WebSocket TTS synthesis."""

    def __init__(self, config: MiniMaxConfig) -> None:
        self.config = config

    def synthesize_to_file(
        self,
        payload: Mapping[str, Any],
        output_path: Path,
        on_progress: Optional[ProgressCallback] = None,
    ) -> list[dict[str, Any]]:
        """Write synthesized audio and return any per-segment subtitles.

        The real network implementation is intentionally isolated here so provider
        contracts and DB tests can exercise all higher layers without credentials.
        """
        _report_progress(on_progress)
        if os.getenv("MINIMAX_E2E_LOCAL_AUDIO", "0") == "1":
            text = str(payload.get("text") or "minimax-local-audio")
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            output_path.write_bytes(build_deterministic_wav(text_hash, "warm_female"))
            return []
        from websockets.sync.client import connect

        audio_chunks: list[bytes] = []
        subtitles: list[dict[str, Any]] = []
        deadline = time.monotonic() + self.config.request_timeout_seconds
        next_heartbeat = time.monotonic() + 5.0
        with connect(
            self.config.tts_websocket_url,
            additional_headers={"Authorization": f"Bearer {self.config.api_key or ''}"},
            open_timeout=min(10.0, self.config.request_timeout_seconds),
            close_timeout=min(1.0, self.config.request_timeout_seconds),
        ) as websocket:
            def receive(phase: str, audio_deadline: Optional[float] = None) -> Any:
                nonlocal next_heartbeat
                idle_deadline = min(deadline, audio_deadline if audio_deadline is not None else time.monotonic() + 15.0)
                while True:
                    now = time.monotonic()
                    remaining = min(deadline, idle_deadline) - now
                    if remaining <= 0:
                        raise TimeoutError(f"MiniMax WebSocket timed out during {phase}")
                    if now >= next_heartbeat:
                        _report_progress(on_progress)
                        next_heartbeat = time.monotonic() + 5.0
                        continue
                    try:
                        message = websocket.recv(timeout=min(remaining, next_heartbeat - now))
                    except TimeoutError:
                        # Keep the lease alive during a bounded wait, without
                        # allowing heartbeat messages to extend the total deadline.
                        continue
                    result = json.loads(str(message))
                    _raise_for_base_resp(result)
                    return result

            # MiniMax WebSocket protocol: connected_success, task_start,
            # task_started, task_continue, audio chunks, task_finished. The
            # task_finish close signal is sent only after the final audio frame;
            # sending it after the first chunk can truncate the MP3 stream.
            connected = receive("connection")
            if str(connected.get("event") or connected.get("status") or "") not in {
                "connected_success",
                "connected",
            }:
                raise RuntimeError("MiniMax WebSocket did not confirm connection")
            websocket.send(_json_dumps({"event": "task_start", **dict(payload)}))
            started = receive("task_start")
            if str(started.get("event") or "") != "task_started":
                raise RuntimeError("MiniMax WebSocket did not start the task")
            websocket.send(_json_dumps({"event": "task_continue", "text": payload.get("text", "")}))
            audio_deadline = time.monotonic() + 15.0
            for _ in range(10000):
                payload_obj = receive("audio", audio_deadline)
                # In word mode only the last chunk of each segment carries
                # its subtitle. The final task frame contains none.
                data = payload_obj.get("data")
                if isinstance(data, dict) and isinstance(data.get("subtitle"), dict):
                    subtitles.append(data["subtitle"])
                audio_hex = _extract_audio_hex(payload_obj)
                if audio_hex:
                    audio_chunks.append(bytes.fromhex(audio_hex))
                    audio_deadline = time.monotonic() + 15.0
                if _is_done_message(payload_obj):
                    if _is_final_audio_message(payload_obj):
                        websocket.send(_json_dumps({"event": "task_finish"}))
                    break
        if not audio_chunks:
            raise RuntimeError("MiniMax WebSocket synthesis returned no audio")
        output_path.write_bytes(b"".join(audio_chunks))
        _report_progress(on_progress)
        return subtitles


class MiniMaxAsyncTTSClient:
    """Boundary for MiniMax async TTS task creation, polling, and download."""

    def __init__(self, config: MiniMaxConfig) -> None:
        self.config = config

    def synthesize_to_file(
        self,
        payload: Mapping[str, Any],
        output_path: Path,
        on_progress: Optional[ProgressCallback] = None,
    ) -> Optional[str]:
        _report_progress(on_progress)
        if self.config.local_audio_enabled:
            text = str(payload.get("text") or "minimax-local-audio")
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            output_path.write_bytes(build_deterministic_wav(text_hash, "warm_female"))
            _report_progress(on_progress)
            return None

        create_response = self._post_json(self.config.tts_async_create_url, payload)
        _report_progress(on_progress)
        _raise_for_base_resp(create_response)
        task_id = create_response.get("task_id")
        if task_id is None:
            raise RuntimeError("MiniMax async TTS create response did not include task_id")
        file_id = create_response.get("file_id")

        query_response: Mapping[str, Any] = create_response
        # P0-稳定性修复：
        # 1) 轮询以墙钟 deadline 为准。旧实现是"次数上限"（max(12, timeout/0.5) 次），
        #    而每次 HTTP 调用自身又带 request_timeout_seconds 超时，
        #    最坏总时长可达 次数上限 × 单次超时（如 360×180s），远超配置意图。
        # 2) 指数退避并封顶，避免高频轮询与重试雪崩。
        # 3) 查询接口的瞬时错误（429/5xx）按可重试处理继续轮询，4xx 立即抛出。
        deadline = time.monotonic() + self.config.request_timeout_seconds
        poll_interval_seconds = 0.5
        max_poll_interval_seconds = 5.0
        while True:
            try:
                query_response = self._get_json(
                    self.config.tts_async_query_url,
                    {"task_id": str(task_id)},
                )
                _report_progress(on_progress)
            except httpx.HTTPStatusError as exc:
                _report_progress(on_progress)
                if 400 <= exc.response.status_code < 500 and exc.response.status_code != 429:
                    raise
                # 429/5xx：瞬时错误，继续轮询直到 deadline
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "MiniMax async TTS query kept failing until timeout"
                    ) from exc
                time.sleep(poll_interval_seconds)
                poll_interval_seconds = min(
                    max_poll_interval_seconds, poll_interval_seconds * 2
                )
                continue
            _raise_for_base_resp(query_response)
            status = str(query_response.get("status") or "").lower()
            if status == "success":
                file_id = query_response.get("file_id") or file_id
                break
            if status in {"failed", "expired"}:
                raise RuntimeError(f"MiniMax async TTS task ended with status {status}")
            if time.monotonic() >= deadline:
                raise TimeoutError("MiniMax async TTS task did not complete before timeout")
            time.sleep(poll_interval_seconds)
            poll_interval_seconds = min(max_poll_interval_seconds, poll_interval_seconds * 2)

        if file_id is None:
            raise RuntimeError("MiniMax async TTS query response did not include file_id")
        bundle = self._download_file(file_id, on_progress=on_progress)
        output_path.write_bytes(bundle.audio_bytes)
        _report_progress(on_progress)
        return bundle.subtitle_text

    def _post_json(self, url: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        _ensure_http_url(url)
        response = httpx.post(
            url,
            headers={
                "Authorization": f"Bearer {self.config.api_key or ''}",
                "Content-Type": "application/json",
            },
            json=dict(payload),
            timeout=self.config.request_timeout_seconds,
        )
        response.raise_for_status()
        return cast(Mapping[str, Any], response.json())

    def _get_json(self, url: str, query: Mapping[str, str]) -> Mapping[str, Any]:
        _ensure_http_url(url)
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {self.config.api_key or ''}"},
            params=dict(query),
            timeout=self.config.request_timeout_seconds,
        )
        response.raise_for_status()
        return cast(Mapping[str, Any], response.json())

    def _download_file(
        self,
        file_id: Any,
        on_progress: Optional[ProgressCallback] = None,
    ) -> SynthesisBundle:
        _report_progress(on_progress)
        _ensure_http_url(self.config.file_retrieve_url)
        response = httpx.get(
            self.config.file_retrieve_url,
            headers={"Authorization": f"Bearer {self.config.api_key or ''}"},
            params={"file_id": str(file_id)},
            timeout=self.config.request_timeout_seconds,
        )
        response.raise_for_status()
        _report_progress(on_progress)
        download_url = _extract_file_download_url(response)
        if download_url is not None:
            _ensure_http_url(download_url)
            _report_progress(on_progress)
            audio_response = httpx.get(
                download_url,
                headers={"Authorization": f"Bearer {self.config.api_key or ''}"},
                timeout=self.config.request_timeout_seconds,
            )
            audio_response.raise_for_status()
            _report_progress(on_progress)
            return _extract_synthesis_bundle(
                audio_response.content,
                audio_response.headers.get("content-type", ""),
            )
        return _extract_synthesis_bundle(
            response.content,
            response.headers.get("content-type", ""),
        )


_SCENE_BACKOFF = (3, 9, 18, 30)
# The server sees arrivals after a WebSocket handshake. Leave one second
# for varying connection times when a full minute of quota was used.
_SCENE_WINDOW_SECONDS = 61.0


class SceneRateGate:
    """Pace chapter synthesis across both workers in this backend process."""

    def __init__(self) -> None:
        rpm = int(os.getenv("MINIMAX_TTS_RPM", "20"))
        if rpm < 1:
            raise ValueError("MINIMAX_TTS_RPM must be positive")
        self._starts: deque[float] = deque(maxlen=rpm)
        self._interval = 60.0 / rpm
        self._next_slot = float("-inf")
        self._changed = Condition()
        self._waiting: dict[object, float] = {}

    def defer(self, seconds: float) -> None:
        with self._changed:
            self._next_slot = max(self._next_slot, time.monotonic() + seconds)

    def acquire(
        self, on_progress: ProgressCallback, *, prefetch: bool = False
    ) -> None:
        # Prefer playback during contention. Age prefetch into the normal
        # queue after two intervals so a long read cannot starve the next day.
        ticket = object()
        with self._changed:
            priority = time.monotonic() + (2 * self._interval if prefetch else 0)
            self._waiting[ticket] = priority
            # Allow a full rolling window, a slot for each waiter and a
            # shared cooldown after aging. Socket timeouts start separately.
            deadline = (
                priority + _SCENE_WINDOW_SECONDS
                + len(self._waiting) * self._interval + max(_SCENE_BACKOFF)
            )
        try:
            while True:
                with self._changed:
                    now = time.monotonic()
                    available = self._next_slot
                    if len(self._starts) == self._starts.maxlen:
                        available = max(available, self._starts[0] + _SCENE_WINDOW_SECONDS)
                    if max(now, available) >= deadline:
                        raise TimeoutError("MiniMax scene rate limit wait exceeded budget")
                    wait = available - now
                    if wait <= 0:
                        if min(self._waiting, key=self._waiting.__getitem__) is ticket:
                            self._starts.append(now)
                            # Allow up to six initial clips without delaying playback.
                            earliest = now - 5 * self._interval
                            self._next_slot = max(earliest, self._next_slot) + self._interval
                            return
                        self._changed.wait(timeout=min(5.0, deadline - now))
                # No database or network I/O while holding the condition.
                if wait > 0:
                    time.sleep(min(5.0, wait))
                on_progress()
        finally:
            with self._changed:
                del self._waiting[ticket]
                self._changed.notify_all()


_scene_gate = SceneRateGate()


class MiniMaxTTSProvider:
    """MiniMax-backed story TTS provider without synthetic browser fallback."""

    provider = "minimax"

    def __init__(
        self,
        config: Optional[MiniMaxConfig] = None,
        client: Optional[MiniMaxAsyncTTSClient] = None,
    ) -> None:
        self.config = config or build_minimax_config()
        self.model = self.config.tts_model
        self.client = client or MiniMaxAsyncTTSClient(self.config)
        self.websocket_client = MiniMaxWebSocketTTSClient(self.config)

    def _telemetry_context(self, operation: str) -> ModelCallContext:
        request = current_request_context()
        return ModelCallContext(
            request_id=request.request_id if request is not None else "untracked",
            operation_id=request.operation_id if request is not None else None,
            feature=(request.feature if request and request.feature else "tts"),
            operation=operation,
            phase="provider",
            provider=self.provider,
            model=self.model,
        )

    def metadata(self) -> StoryTTSProviderMetadata:
        available = bool(self.config.api_key) or self.config.local_audio_enabled
        media_type = "audio/wav" if self.config.local_audio_enabled else "audio/mpeg"
        return StoryTTSProviderMetadata(
            provider=self.provider,
            model=self.model,
            playback_mode="audio" if available else "unavailable",
            media_type=media_type if available else None,
            available=available,
            backend_audio_enabled=available,
        )

    def build_async_create_payload(
        self,
        text: str,
        voice_id: str,
        speed: float,
        *,
        emotion: Optional[str] = None,
        vocal_cue: Optional[str] = None,
    ) -> Dict[str, Any]:
        if emotion is not None and emotion not in MINIMAX_NATIVE_EMOTIONS:
            raise ValueError(f"Unsupported MiniMax emotion: {emotion}")
        rendered_text = text.strip()
        if vocal_cue:
            rendered_text = f"{vocal_cue.strip()} {rendered_text}".strip()
        voice_setting: Dict[str, Any] = {
            "voice_id": _map_voice_id(voice_id),
            "speed": speed,
            "vol": 1.0,
            "pitch": 0,
        }
        if emotion is not None:
            voice_setting["emotion"] = emotion
        return {
            "model": self.model,
            "text": rendered_text,
            "language_boost": "auto",
            "voice_setting": voice_setting,
            "audio_setting": {
                "audio_sample_rate": 32000,
                "bitrate": 128000,
                "format": "mp3",
                "channel": 1,
            },
        }

    def build_websocket_start_payload(
        self,
        text: str,
        voice_id: str,
        speed: float,
        *,
        emotion: Optional[str] = None,
        vocal_cue: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = self.build_async_create_payload(
            text,
            voice_id,
            speed,
            emotion=emotion,
            vocal_cue=vocal_cue,
        )
        # Async uses audio_sample_rate. WebSocket task_start names it sample_rate.
        audio = payload["audio_setting"]
        audio["sample_rate"] = audio.pop("audio_sample_rate")
        payload["stream"] = False
        if re.fullmatch(r"speech-(?:2\.8|2\.6|02|01)-(?:hd|turbo)", self.model):
            payload.update(subtitle_enable=True, subtitle_type="word")
        payload.pop("language_boost", None)
        return payload

    def build_websocket_task_messages(
        self,
        text: str,
        voice_id: str,
        speed: float,
        *,
        emotion: Optional[str] = None,
        vocal_cue: Optional[str] = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """Build the official MiniMax task_start/continue/finish frames."""
        start_payload = self.build_websocket_start_payload(
            text, voice_id, speed, emotion=emotion, vocal_cue=vocal_cue
        )
        return (
            {"event": "task_start", **start_payload},
            {"event": "task_continue", "text": start_payload["text"]},
            {"event": "task_finish"},
        )

    def synthesize(
        self,
        context: Dict[str, Any],
        voice_id: str,
        speed: float,
        on_progress: Optional[ProgressCallback] = None,
    ) -> GeneratedSpeech:
        _report_progress(on_progress)
        if not self.config.api_key and not self.config.local_audio_enabled:
            raise TTSProviderUnavailableError("MiniMax TTS is not configured")

        text = str(context["text"])
        if len(text) > self.config.tts_max_chars:
            raise TTSProviderUnavailableError("Story chapter exceeds MiniMax TTS limit")
        controls = effective_controls(context.get("speech_controls"), text, voice_id)
        text_hash = audio_key(str(context["text_hash"]), controls)
        extension = "wav" if self.config.local_audio_enabled else "mp3"
        media_type = "audio/wav" if extension == "wav" else "audio/mpeg"
        file_name = (
            f"{_safe_token(text_hash)}-{_safe_token(voice_id)}-"
            f"{_safe_token(self.provider)}-{_safe_token(self.model)}-"
            f"speed-{_normalized_speed_token(speed)}-cache-v{VOICE_ASSET_VERSION}.{extension}"
        )
        self.config.voice_asset_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.config.voice_asset_dir / file_name
        subtitle_path = output_path.with_suffix(".srt")
        duration_ms: Optional[int] = None
        subtitle_text: Optional[str] = None
        if output_path.exists():
            try:
                duration_ms = _validated_audio_duration_ms(output_path, extension)
            except Exception:
                output_path.unlink(missing_ok=True)
            if subtitle_path.exists():
                subtitle_text = subtitle_path.read_text(encoding="utf-8")
        if duration_ms is None:
            payload = self.build_async_create_payload(
                text,
                voice_id,
                speed,
                emotion=context.get("emotion"),
                vocal_cue=context.get("vocal_cue"),
            )
            apply_controls(payload, text.strip(), controls, websocket=False)
            temporary_path: Optional[Path] = None
            temporary_subtitle: Optional[Path] = None
            attempt_started_at = time.monotonic()
            telemetry_context: Optional[ModelCallContext] = None
            try:
                descriptor, temporary_name = tempfile.mkstemp(
                    dir=self.config.voice_asset_dir,
                    prefix=f".{file_name}.",
                    suffix=f".{extension}",
                )
                os.close(descriptor)
                temporary_path = Path(temporary_name)
                telemetry_context = self._telemetry_context("tts_synthesis")
                subtitle_text = self.client.synthesize_to_file(
                    payload,
                    temporary_path,
                    on_progress=on_progress,
                )
                duration_ms = _validated_audio_duration_ms(temporary_path, extension)
                paragraph_cues = self._paragraph_cues(
                    context,
                    subtitle_text,
                    duration_ms,
                )
                if subtitle_text:
                    subtitle_descriptor, subtitle_name = tempfile.mkstemp(
                        dir=self.config.voice_asset_dir,
                        prefix=f".{subtitle_path.name}.",
                        suffix=".tmp",
                    )
                    os.close(subtitle_descriptor)
                    temporary_subtitle = Path(subtitle_name)
                    temporary_subtitle.write_text(subtitle_text, encoding="utf-8")
                    os.replace(temporary_subtitle, subtitle_path)
                    temporary_subtitle = None
                os.replace(temporary_path, output_path)
                emit_model_call(
                    telemetry_context,
                    "success",
                    attempt_started_at,
                    output_size=output_path.stat().st_size,
                )
                temporary_path = None
            except Exception as error:
                if telemetry_context is not None:
                    emit_model_call(
                        telemetry_context,
                        "failure",
                        attempt_started_at,
                        error=error,
                    )
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
                if temporary_subtitle is not None:
                    temporary_subtitle.unlink(missing_ok=True)
                if isinstance(error, TTSSynthesisCancelled):
                    raise
                raise TTSProviderUnavailableError("MiniMax TTS generation failed") from error
        else:
            paragraph_cues = self._paragraph_cues(context, subtitle_text, duration_ms)

        return GeneratedSpeech(
            storage_path=f"/api/voice-reading/audio/{file_name}",
            duration_ms=duration_ms,
            provider=self.provider,
            model=self.model,
            media_type=media_type,
            playback_mode="audio",
            paragraph_cues=paragraph_cues,
        )

    def synthesize_scene(
        self,
        context: Dict[str, Any],
        voice_id: str,
        speed: float,
        on_progress: Optional[ProgressCallback] = None,
    ) -> GeneratedSpeech:
        """Generate one independently cacheable scene for queue playback."""
        _report_progress(on_progress)
        scene_context = dict(context)
        scene_text = str(scene_context.get("text") or "").strip()
        scene_context["text"] = scene_text
        scene_context["paragraphs"] = [scene_text]
        if self.config.local_audio_enabled:
            return self.synthesize(scene_context, voice_id, speed, on_progress=on_progress)

        controls = effective_controls(scene_context.get("speech_controls"), scene_text, voice_id)
        designed = scene_context.get("designed")
        if designed:
            if not story_voice_design.valid_id(designed.get("id")):
                raise ValueError("Invalid saved character voice")
            controls.pop("mix_voice_id", None)
            controls.pop("mix_percent", None)
        text_hash = audio_key(str(scene_context["text_hash"]), controls)
        if designed:
            text_hash = audio_key(text_hash, designed)
        file_name = (
            f"{_safe_token(text_hash)}-{_safe_token(voice_id)}-scene-"
            f"{_safe_token(self.provider)}-{_safe_token(self.model)}-"
            f"speed-{_normalized_speed_token(speed)}-cache-v{VOICE_ASSET_VERSION}.mp3"
        )
        self.config.voice_asset_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.config.voice_asset_dir / file_name
        duration_ms: Optional[int] = None
        words: WordCues = ()
        if output_path.exists():
            try:
                duration_ms = _validated_audio_duration_ms(output_path, "mp3")
            except Exception:
                output_path.unlink(missing_ok=True)
            else:
                words = minimax_word_cues.cached_words(output_path, [duration_ms])[0]
        if duration_ms is None:
            payload = self.build_websocket_start_payload(
                scene_text,
                voice_id,
                speed,
                emotion=scene_context.get("emotion"),
                vocal_cue=scene_context.get("vocal_cue"),
            )
            payload["voice_setting"]["pitch"] = int(scene_context.get("pitch", 0))
            if designed:
                payload["voice_setting"].update(voice_id=designed["id"], pitch=designed["pitch"])
            apply_controls(payload, scene_text, controls, websocket=True)
            descriptor, temporary_name = tempfile.mkstemp(
                dir=self.config.voice_asset_dir,
                prefix=f".{file_name}.",
                suffix=".mp3",
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            attempt_started_at = time.monotonic()
            telemetry_context: Optional[ModelCallContext] = None
            try:
                # Only background jobs have a renewable lease. Interactive
                # voice previews must not block an HTTP request on backoff.
                retry_index = 0
                while True:
                    if on_progress is not None:
                        _scene_gate.acquire(
                            on_progress,
                            prefetch=scene_context.get("source_type") == "recommended_prefetch",
                        )
                    attempt_started_at = time.monotonic()
                    telemetry_context = replace(
                        self._telemetry_context("tts_scene"),
                        attempt=retry_index + 1,
                        retry_index=retry_index,
                    )
                    try:
                        subtitles = self.websocket_client.synthesize_to_file(
                            payload, temporary_path, on_progress=on_progress
                        )
                        break
                    except MiniMaxBusinessError as rejection:
                        if not rejection.retryable or on_progress is None:
                            raise
                        delay = _SCENE_BACKOFF[min(retry_index, len(_SCENE_BACKOFF) - 1)]
                        _scene_gate.defer(delay)
                        if retry_index == len(_SCENE_BACKOFF):
                            raise
                        emit_model_call(
                            telemetry_context, "failure", attempt_started_at, error=rejection
                        )
                        telemetry_context = None
                        retry_index += 1
                _report_progress(on_progress)
                calibrated = None
                if controls.get("pauses") and not payload["text"].endswith(scene_text):
                    calibrated = _calibrate_pauses(
                        temporary_path, subtitles, payload["text"], scene_text,
                        self.config.request_timeout_seconds, on_progress,
                    )
                pause_after_ms = int(scene_context.get("pause_after_ms") or 0)
                if pause_after_ms > 0:
                    padded_descriptor, padded_name = tempfile.mkstemp(
                        dir=self.config.voice_asset_dir,
                        prefix=f".{file_name}.pause-",
                        suffix=".mp3",
                    )
                    os.close(padded_descriptor)
                    padded_path = Path(padded_name)
                    try:
                        _append_silence_to_mp3(
                            temporary_path,
                            padded_path,
                            pause_after_ms,
                            timeout_seconds=self.config.request_timeout_seconds,
                            on_progress=on_progress,
                        )
                        os.replace(padded_path, temporary_path)
                    finally:
                        padded_path.unlink(missing_ok=True)
                duration_ms = _validated_audio_duration_ms(temporary_path, "mp3")
                words = calibrated or minimax_word_cues.scene_words(
                    subtitles, payload["text"], scene_text, duration_ms,
                )
                minimax_word_cues.cache_words(temporary_path, output_path, [words])
                os.replace(temporary_path, output_path)
                emit_model_call(
                    telemetry_context,
                    "success",
                    attempt_started_at,
                    output_size=output_path.stat().st_size,
                )
            except Exception as error:
                if telemetry_context is not None:
                    emit_model_call(
                        telemetry_context,
                        "failure",
                        attempt_started_at,
                        error=error,
                    )
                temporary_path.unlink(missing_ok=True)
                if isinstance(error, TTSSynthesisCancelled):
                    raise
                raise TTSProviderUnavailableError(
                    "MiniMax WebSocket scene TTS generation failed"
                ) from error
        return GeneratedSpeech(
            storage_path=f"/api/voice-reading/audio/{file_name}",
            duration_ms=duration_ms,
            provider=self.provider,
            model=self.model,
            media_type="audio/mpeg",
            playback_mode="audio",
            paragraph_cues=(ParagraphCue(0, 0, int(duration_ms), words),),
        )

    def assemble_scenes(
        self,
        scene_storage_paths: list[str],
        context: Dict[str, Any],
        voice_id: str,
        speed: float,
        on_progress: Optional[ProgressCallback] = None,
    ) -> GeneratedSpeech:
        """Concatenate validated scene MP3s into the reusable chapter asset."""
        _report_progress(on_progress)
        if self.config.local_audio_enabled:
            return self.synthesize(context, voice_id, speed, on_progress=on_progress)
        scene_paths: list[Path] = []
        scene_seconds: list[float] = []
        sample_rates: list[int] = []
        for storage_path in scene_storage_paths:
            _report_progress(on_progress)
            file_name = Path(urlparse(storage_path).path).name
            path = (self.config.voice_asset_dir / file_name).resolve()
            path.relative_to(self.config.voice_asset_dir.resolve())
            if not path.is_file():
                raise TTSProviderUnavailableError("MiniMax scene asset is missing")
            seconds, sample_rate = _audio_timing(path, "mp3")
            scene_seconds.append(seconds)
            sample_rates.append(sample_rate)
            scene_paths.append(path)
        if not scene_paths:
            raise TTSProviderUnavailableError("No MiniMax scenes to assemble")

        text_hash = str(context["text_hash"])
        file_name = (
            f"{_safe_token(text_hash)}-{_safe_token(voice_id)}-"
            f"{_safe_token(self.provider)}-{_safe_token(self.model)}-"
            f"speed-{_normalized_speed_token(speed)}-cache-v{VOICE_ASSET_VERSION}.mp3"
        )
        self.config.voice_asset_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.config.voice_asset_dir / file_name
        durations = [round(seconds * 1000) for seconds in scene_seconds]
        words: list[WordCues] = []
        if not output_path.exists():
            list_descriptor, list_name = tempfile.mkstemp(
                dir=self.config.voice_asset_dir, prefix=".concat-", suffix=".txt"
            )
            os.close(list_descriptor)
            list_path = Path(list_name)
            descriptor, temporary_name = tempfile.mkstemp(
                dir=self.config.voice_asset_dir, prefix=f".{file_name}.", suffix=".mp3"
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            try:
                ffmpeg_binary = shutil.which("ffmpeg")
                if ffmpeg_binary is None:
                    raise FileNotFoundError("ffmpeg is required to assemble scene audio")
                words = [
                    minimax_word_cues.cached_words(path, [duration])[0]
                    for path, duration in zip(scene_paths, durations)
                ]
                if context.get("cast_join"):
                    offsets = context.get("cast_offsets", [])
                    report = _assemble_cast(
                        ffmpeg_binary, scene_paths, temporary_path,
                        self.config.request_timeout_seconds, on_progress,
                        measure=len(words) > 1 and len(offsets) == len(words) and all(words),
                    )
                    words = [minimax_word_cues.join_cast_words(words, offsets, sample_rates, report)]
                else:
                    list_path.write_text(
                        "\n".join(
                            "file '" + str(path).replace("'", "'\\''") + "'"
                            for path in scene_paths
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    inputs = ["-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy"]
                    _run_ffmpeg(
                        [ffmpeg_binary, "-nostdin", "-y", *inputs, str(temporary_path)],
                        timeout_seconds=self.config.request_timeout_seconds,
                        on_progress=on_progress,
                    )
                minimax_word_cues.cache_words(temporary_path, output_path, words)
                os.replace(temporary_path, output_path)
            except Exception as error:
                temporary_path.unlink(missing_ok=True)
                if isinstance(error, TTSSynthesisCancelled):
                    raise
                raise TTSProviderUnavailableError(
                    "MiniMax scene assembly failed"
                ) from error
            finally:
                list_path.unlink(missing_ok=True)
        duration_ms = _validated_audio_duration_ms(output_path, "mp3")
        if not words:
            words = minimax_word_cues.cached_words(
                output_path, [duration_ms] if context.get("cast_join") else durations
            )
        cues: list[ParagraphCue] = []
        if context.get("cast_join"):
            cues.append(ParagraphCue(0, 0, duration_ms, words[0]))
        else:
            # concat copies packets. Round chapter boundaries once, never each
            # individual clip, and anchor the last cue to the finished file.
            cursor = 0
            elapsed = 0.0
            for index, seconds in enumerate(scene_seconds):
                _report_progress(on_progress)
                elapsed += seconds
                end = duration_ms if index == len(scene_seconds) - 1 else round(elapsed * 1000)
                if not cursor < end <= duration_ms:
                    raise TTSProviderUnavailableError("Inconsistent MiniMax scene timeline")
                cues.append(ParagraphCue(index, cursor, end, words[index]))
                cursor = end
        _report_progress(on_progress)
        return GeneratedSpeech(
            storage_path=f"/api/voice-reading/audio/{file_name}",
            duration_ms=duration_ms,
            provider=self.provider,
            model=self.model,
            media_type="audio/mpeg",
            playback_mode="audio",
            paragraph_cues=tuple(cues),
        )

    def _paragraph_cues(
        self,
        context: Mapping[str, Any],
        subtitle_text: Optional[str],
        duration_ms: int,
    ) -> tuple[ParagraphCue, ...]:
        paragraphs = [
            str(value)
            for value in context.get("paragraphs", [])
            if str(value).strip()
        ]
        if not paragraphs:
            return ()
        if subtitle_text:
            return _align_paragraph_cues(
                paragraphs,
                _parse_srt_cues(subtitle_text),
                audio_duration_ms=duration_ms,
            )
        # When the MiniMax response does not ship subtitle metadata we still
        # need to emit cues for every paragraph we generated so playback does
        # not pause mid-sentence.  The remote t2a_async_v2 endpoint has
        # historically returned ``.titles``/``.extra`` JSON alongside the audio
        # rather than an SRT file, in which case ``subtitle_text`` is None.
        # The proportional split keeps the audio aligned with the chapter
        # paragraphs by weighting each segment by its word count.
        from src.services.story_tts_provider import _proportional_paragraph_cues

        return _proportional_paragraph_cues(paragraphs, duration_ms)

    def is_valid_cached_asset(self, storage_path: str) -> bool:
        """Return whether a stored MiniMax asset is safe to reuse."""
        try:
            file_name = Path(urlparse(storage_path).path).name
            expected_extension = "wav" if self.config.local_audio_enabled else "mp3"
            if not file_name or not file_name.endswith(f".{expected_extension}"):
                return False
            asset_path = (self.config.voice_asset_dir / file_name).resolve()
            asset_path.relative_to(self.config.voice_asset_dir.resolve())
            if not asset_path.is_file():
                return False
            _validated_audio_duration_ms(asset_path, expected_extension)
        except (OSError, RuntimeError, ValueError):
            return False
        return True


def _report_progress(on_progress: Optional[ProgressCallback]) -> None:
    if on_progress is not None:
        on_progress()


def _map_voice_id(voice_id: str) -> str:
    if is_supported_voice(voice_id):
        return LEGACY_VOICE_ALIASES.get(voice_id, voice_id)
    return "female-shaonv"


def _safe_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-_")
    return token or "unknown"


def _normalized_speed_token(speed: float) -> str:
    if speed <= 0:
        raise ValueError("MiniMax TTS speed must be positive")
    return f"float64-{struct.pack('!d', float(speed)).hex()}"


@lru_cache(maxsize=256)
def _packet_seconds(audio_path: Path, file_identity: tuple[int, ...]) -> float:
    """Count audio packets for streams whose Xing/Info frame count is unset.

    The stat identity keeps an atomic replacement at the same path from
    reusing old timing. Never include the stream header or ID3 tags as audio.
    """
    probe = shutil.which("ffprobe")
    if not probe:
        raise FileNotFoundError("ffprobe is required to time streamed MP3 audio")
    raw = _run_ffmpeg(
        [probe, "-v", "error", "-f", "mp3", "-select_streams", "a:0",
         "-show_entries", "stream=time_base:packet=duration", "-of", "json", str(audio_path)],
        timeout_seconds=5, on_progress=None, capture_stdout=True,
    )
    parsed = json.loads(raw)
    ticks = sum(int(packet["duration"]) for packet in parsed["packets"])
    return float(ticks * Fraction(parsed["streams"][0]["time_base"]))


def _audio_timing(audio_path: Path, extension: str) -> tuple[float, int]:
    try:
        mutagen_file = cast(Any, getattr(mutagen, "File"))
        audio = mutagen_file(audio_path)
        expected_type = MP3 if extension == "mp3" else WAVE
        if not isinstance(audio, expected_type):
            raise ValueError(f"expected valid {extension} audio")
        duration_seconds = getattr(audio.info, "length", None)
        if extension == "mp3" and not duration_seconds:
            stat = audio_path.stat()
            duration_seconds = _packet_seconds(
                audio_path, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            )
        if not duration_seconds or duration_seconds <= 0:
            raise ValueError("audio duration is missing or invalid")
        return float(duration_seconds), int(getattr(audio.info, "sample_rate", 0) or 0)
    except Exception as error:
        raise RuntimeError("MiniMax TTS generated invalid audio") from error


def _validated_audio_duration_ms(audio_path: Path, extension: str) -> int:
    seconds, _ = _audio_timing(audio_path, extension)
    return max(1, round(seconds * 1000))


def _cast_gain(
    binary: str, path: Path, timeout_seconds: float, on_progress: Optional[ProgressCallback]
) -> float:
    """Measure once and use a constant gain so the delivery within each line survives."""
    report = _run_ffmpeg(
        [
            binary, "-nostdin", "-hide_banner", "-nostats", "-i", str(path),
            "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-",
        ],
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
    )
    summary = report.rpartition(b"Summary:")[2]
    integrated = re.search(rb"\bI:\s*(-?\d+(?:\.\d+)?) LUFS", summary)
    peak = re.search(rb"Peak:\s*(-?\d+(?:\.\d+)?) dBFS", summary)
    # Silence and clips shorter than the measurement window have no useful level.
    if not integrated or not peak or float(integrated[1]) <= -60:
        return 0.0
    return max(-12.0, min(12.0, -21.0 - float(integrated[1]), -2.0 - float(peak[1])))


def _assemble_cast(
    binary: str, paths: list[Path], output: Path, timeout: float, progress: Optional[ProgressCallback],
    *, measure: bool = False,
) -> bytes:
    """Limit open decoders while encoding the whole paragraph to MP3 only once."""
    batch_size = 32
    reports = []

    def run(args: list[str], destination: Path) -> None:
        report = _run_ffmpeg(
            [binary, "-nostdin", "-y", *args, str(destination)],
            timeout_seconds=timeout, on_progress=progress,
        )
        if measure:
            reports.append(report)

    def encode_batch(start: int, options: list[str], destination: Path) -> None:
        nonlocal measure
        batch = paths[start:start + batch_size]
        gains = [_cast_gain(binary, path, timeout, progress) for path in batch]
        args = _cast_join_args(batch, gains, start, len(paths), measure=measure)
        try:
            run([*args, *options], destination)
        except subprocess.CalledProcessError as error:
            # Some FFmpeg builds lack the optional sample counter. Retry only
            # this batch with the original filters and discard partial timing.
            if not measure or not re.search(
                rb"(?:no such filter|error|option)[^\n]*astats|astats[^\n]*(?:error|option|unable)",
                error.stderr or b"", re.IGNORECASE,
            ):
                raise
            measure = False
            reports.clear()
            run([*_cast_join_args(batch, gains, start, len(paths)), *options], destination)

    if len(paths) <= batch_size:
        encode_batch(0, ["-b:a", "128k"], output)
        return b"\n".join(reports)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".cast-") as folder:
        entries = []
        for start in range(0, len(paths), batch_size):
            part = Path(folder) / f"{start}.wav"
            encode_batch(start, ["-ar", "32000", "-ac", "1", "-c:a", "pcm_s16le"], part)
            entries.append(f"file {part.name}\n")
        playlist = Path(folder) / "parts.txt"
        playlist.write_text("".join(entries), encoding="utf-8")
        run(["-f", "concat", "-i", str(playlist), "-b:a", "128k"], output)
    return b"\n".join(reports)


def _cast_join_args(
    paths: list[Path], gains: list[float], start: int, total: int, *, measure: bool = False
) -> list[str]:
    """Trim only facing edges. Preserve breaths, inner pauses and paragraph timing."""
    trim = "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.10:detection=peak"
    filters = []
    inputs = []
    for i, path in enumerate(paths):
        inputs.extend(["-i", str(path)])
        effects = []
        # Count samples in the same decode pass that cuts silence. Raw MP3
        # durations include both the removed pauses and encoder padding.
        stats = f"{start + i}=measure_perchannel=none:measure_overall=Number_of_samples"
        if measure:
            effects.append(f"astats@input{stats}")
        if start + i:
            effects.append(trim)
        if measure:
            effects.append(f"astats@head{stats}")
        if start + i < total - 1:
            effects.extend(["areverse", trim, "areverse"])
        if measure:
            effects.append(f"astats@kept{stats}")
        effects.append(f"volume={gains[i]:.2f}dB")
        filters.append(f"[{i}:a]{','.join(effects)},asetpts=PTS-STARTPTS[line{i}]")
    tracks = "".join(f"[line{i}]" for i in range(len(paths)))
    filters.append(f"{tracks}concat=n={len(paths)}:v=0:a=1[joined]")
    return [*inputs, "-filter_complex", ";".join(filters), "-map", "[joined]"]


def _run_ffmpeg(
    argv: list[str], *, timeout_seconds: float, on_progress: Optional[ProgressCallback],
    capture_stdout: bool = False,
) -> bytes:
    """Poll progress while owning, and always reap, the audio conversion child."""
    _report_progress(on_progress)
    deadline = time.monotonic() + timeout_seconds
    with subprocess.Popen(  # nosec B603 - fixed ffmpeg argv, no shell
        argv, stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            while True:
                _report_progress(on_progress)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout_seconds)
                try:
                    stdout, stderr = process.communicate(timeout=min(5.0, remaining))
                except subprocess.TimeoutExpired:
                    continue
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, argv, stderr=stderr)
                _report_progress(on_progress)
                return stdout if capture_stdout else stderr
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()


def _calibrate_pauses(
    path: Path, subtitles: object, rendered: str, text: str, timeout: float,
    progress: Optional[ProgressCallback],
) -> Optional[WordCues]:
    """The native pause can include additional leading and trailing silence."""
    executable = shutil.which("ffmpeg")
    if not executable:
        return None
    try:
        words = minimax_word_cues.scene_words(
            subtitles, rendered, text, _validated_audio_duration_ms(path, "mp3"),
        )
        if not words:
            return None
        source = [executable, "-nostdin", "-y", "-hide_banner", "-i", str(path)]
        report = _run_ffmpeg(
            [*source, "-af", "silencedetect=noise=-42dB:d=0.04", "-f", "null", "-"],
            timeout_seconds=timeout, on_progress=progress,
        )
        edits = narration_pauses.edits(report, rendered, text, words)
        if not edits:
            return None
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            adjusted = Path(directory) / "adjusted.mp3"
            _run_ffmpeg(
                [*source, "-filter_complex", narration_pauses.pause_filter(edits), "-map", "[output]",
                 "-ar", "32000", "-ac", "1", "-b:a", "128k", str(adjusted)],
                timeout_seconds=timeout, on_progress=progress,
            )
            shifted = narration_pauses.adjusted_words(
                edits, words, _validated_audio_duration_ms(adjusted, "mp3"),
            )
            if shifted:
                os.replace(adjusted, path)
            return shifted
    except (OSError, ValueError, subprocess.SubprocessError):
        # Keep the original speech and its native pause if the gap cannot be edited.
        emit_diagnostic("voice_stage", phase="pause", outcome="fallback", reason="native_pause")
        return None


def _append_silence_to_mp3(
    input_path: Path,
    output_path: Path,
    pause_after_ms: int,
    *,
    timeout_seconds: float,
    on_progress: Optional[ProgressCallback] = None,
) -> None:
    """Append a planned scene pause while keeping the cached asset self-contained."""
    pause_seconds = max(0.0, float(pause_after_ms) / 1000.0)
    ffmpeg_binary = shutil.which("ffmpeg")
    if ffmpeg_binary is None:
        raise FileNotFoundError("ffmpeg is required to append scene silence")
    _run_ffmpeg(
        [
            ffmpeg_binary,
            "-nostdin",
            "-y",
            "-i",
            str(input_path),
            "-f",
            "lavfi",
            "-t",
            str(pause_seconds),
            "-i",
            "anullsrc=channel_layout=mono:sample_rate=32000",
            "-filter_complex",
            "[0:a][1:a]concat=n=2:v=0:a=1[out]",
            "-map",
            "[out]",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(output_path),
        ],
        timeout_seconds=timeout_seconds,
        on_progress=on_progress,
    )


def _json_dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _extract_audio_hex(payload: Mapping[str, Any]) -> Optional[str]:
    candidates = [payload.get("audio")]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.extend([data.get("audio"), data.get("audio_hex")])
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _is_done_message(payload: Mapping[str, Any]) -> bool:
    if _is_final_audio_message(payload):
        return True
    candidates = [payload.get("status"), payload.get("event")]
    data = payload.get("data")
    if isinstance(data, Mapping):
        if data.get("is_final") is True:
            return True
        candidates.extend([data.get("status"), data.get("event")])
    return any(
        str(candidate).lower() in {"done", "finished", "complete", "task_finished", "task_failed"}
        for candidate in candidates
    )


def _is_final_audio_message(payload: Mapping[str, Any]) -> bool:
    if payload.get("is_final") is True:
        return True
    data = payload.get("data")
    return isinstance(data, Mapping) and data.get("is_final") is True


class MiniMaxBusinessError(RuntimeError):
    """Provider business codes survive wrapping without retaining private text."""

    def __init__(self, code: int) -> None:
        self.provider_code = str(code)
        self.retryable = code in (1002, 1039)
        if self.retryable:
            self.category = "rate_limit"
        elif code == 2056:
            self.category = "capacity"
        super().__init__(f"MiniMax TTS provider rejected request (code={code})")


def _raise_for_base_resp(payload: Mapping[str, Any]) -> None:
    base_resp = payload.get("base_resp")
    if not isinstance(base_resp, Mapping):
        return
    raw_status = base_resp.get("status_code") or 0
    status_code = int(raw_status)
    if status_code == 2056 and str(raw_status) != "2056":
        raise MiniMaxBusinessError(-1)
    if status_code != 0:
        raise MiniMaxBusinessError(status_code)


def _extract_file_download_url(response: httpx.Response) -> Optional[str]:
    content_type = response.headers.get("content-type", "").lower()
    if "json" not in content_type:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, Mapping):
        return None

    candidates: list[Any] = [
        payload.get("download_url"),
        payload.get("url"),
    ]
    file_payload = payload.get("file")
    if isinstance(file_payload, Mapping):
        candidates.extend([file_payload.get("download_url"), file_payload.get("url")])
    data_payload = payload.get("data")
    if isinstance(data_payload, Mapping):
        candidates.extend([data_payload.get("download_url"), data_payload.get("url")])
        data_file = data_payload.get("file")
        if isinstance(data_file, Mapping):
            candidates.extend([data_file.get("download_url"), data_file.get("url")])

    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _extract_audio_file_bytes(content: bytes, content_type: str) -> bytes:
    return _extract_synthesis_bundle(content, content_type).audio_bytes


def _extract_synthesis_bundle(content: bytes, content_type: str) -> SynthesisBundle:
    try:
        archive = tarfile.open(fileobj=BytesIO(content), mode="r:*")
    except tarfile.ReadError:
        return SynthesisBundle(audio_bytes=content)
    with archive:
        regular_members = [member for member in archive.getmembers() if member.isfile()]
        audio_member = next(
            (
                member
                for member in regular_members
                if member.name.lower().endswith((".mp3", ".wav", ".flac"))
            ),
            None,
        )
        if audio_member is None:
            return SynthesisBundle(audio_bytes=content)
        extracted_audio = archive.extractfile(audio_member)
        if extracted_audio is None:
            return SynthesisBundle(audio_bytes=content)
        subtitle_member = next(
            (member for member in regular_members if member.name.lower().endswith(".srt")),
            None,
        )
        subtitle_text: Optional[str] = None
        if subtitle_member is not None:
            extracted_subtitle = archive.extractfile(subtitle_member)
            if extracted_subtitle is not None:
                subtitle_text = extracted_subtitle.read().decode("utf-8-sig")
        return SynthesisBundle(
            audio_bytes=extracted_audio.read(),
            subtitle_text=subtitle_text,
        )


_SRT_TIMESTAMP = re.compile(
    r"^(?P<start_h>\d{2}):(?P<start_m>\d{2}):(?P<start_s>\d{2})[,.](?P<start_ms>\d{3})"
    r"\s+-->\s+"
    r"(?P<end_h>\d{2}):(?P<end_m>\d{2}):(?P<end_s>\d{2})[,.](?P<end_ms>\d{3})$"
)


def _parse_srt_cues(subtitle_text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    normalized_subtitles = subtitle_text.replace("\r\n", "\n").strip()
    for block in re.split(r"\n\s*\n", normalized_subtitles):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        timestamp_index = next(
            (index for index, line in enumerate(lines) if _SRT_TIMESTAMP.match(line)),
            None,
        )
        if timestamp_index is None or timestamp_index + 1 >= len(lines):
            continue
        match = _SRT_TIMESTAMP.match(lines[timestamp_index])
        if match is None:
            continue
        start_ms = _srt_timestamp_ms(match, "start")
        end_ms = _srt_timestamp_ms(match, "end")
        if end_ms <= start_ms or (cues and start_ms < cues[-1].end_ms):
            raise ValueError("MiniMax subtitles contain invalid timestamps")
        cues.append(
            SubtitleCue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=" ".join(lines[timestamp_index + 1 :]),
            )
        )
    if not cues:
        raise ValueError("MiniMax subtitles contain no sentence cues")
    return cues


def _srt_timestamp_ms(match: re.Match[str], prefix: str) -> int:
    return (
        int(match.group(f"{prefix}_h")) * 3_600_000
        + int(match.group(f"{prefix}_m")) * 60_000
        + int(match.group(f"{prefix}_s")) * 1_000
        + int(match.group(f"{prefix}_ms"))
    )


def _align_paragraph_cues(
    paragraphs: list[str],
    subtitle_cues: list[SubtitleCue],
    *,
    audio_duration_ms: int,
) -> tuple[ParagraphCue, ...]:
    if not paragraphs or audio_duration_ms <= 0:
        raise ValueError("Cannot align MiniMax subtitles without chapter content")
    starts: list[int] = []
    subtitle_index = 0
    for paragraph in paragraphs:
        normalized_paragraph = _normalize_alignment_text(paragraph)
        if not normalized_paragraph or subtitle_index >= len(subtitle_cues):
            raise ValueError("Could not align MiniMax subtitles to story paragraphs")
        starts.append(subtitle_cues[subtitle_index].start_ms)
        accumulated = ""
        while subtitle_index < len(subtitle_cues):
            accumulated += _normalize_alignment_text(subtitle_cues[subtitle_index].text)
            subtitle_index += 1
            if accumulated == normalized_paragraph:
                break
            if not normalized_paragraph.startswith(accumulated):
                raise ValueError("Could not align MiniMax subtitles to story paragraphs")
        else:
            raise ValueError("Could not align MiniMax subtitles to story paragraphs")
    if starts != sorted(starts) or starts[-1] >= audio_duration_ms:
        raise ValueError("MiniMax paragraph cues are outside the chapter duration")
    return tuple(
        ParagraphCue(
            paragraph_index=index,
            start_ms=start,
            end_ms=starts[index + 1] if index + 1 < len(starts) else audio_duration_ms,
        )
        for index, start in enumerate(starts)
    )


def _normalize_alignment_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _ensure_http_url(url: str) -> None:
    scheme = urlparse(url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("MiniMax async TTS URLs must use http or https")
