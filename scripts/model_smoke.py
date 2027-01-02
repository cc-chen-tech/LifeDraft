#!/usr/bin/env python3
"""Protected release smoke for real text, image, TTS, and projection providers.

This script intentionally records only check metadata.  Model prompts and
responses are never written to the report or to the smoke log.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.request import Request, urlopen


# Direct CLI execution sets sys.path[0] to scripts/, not the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPORT_SCHEMA_VERSION = 1
FIXTURE_PREFIX = "release-model-smoke"


def _check_audio_runtime() -> None:
    """Exercise real scene assembly offline before any paid provider calls."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise FileNotFoundError("ffmpeg is required for production scene assembly")

    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider

    with tempfile.TemporaryDirectory(prefix="model-smoke-audio-runtime-") as directory:
        root = Path(directory)
        scene = root / "silence.mp3"
        subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "0.1", str(scene)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
        )
        provider = MiniMaxTTSProvider(config=MiniMaxConfig.from_env(env={}, voice_asset_dir=root))
        speech = provider.assemble_scenes(
            ["/api/voice-reading/audio/silence.mp3"] * 2,
            {"text_hash": "runtime-preflight", "text": "Synthetic audio check.",
             "paragraphs": ["Synthetic audio check."]},
            "warm_female", 1.0,
        )
        if not provider.is_valid_cached_asset(speech.storage_path):
            raise ValueError("offline scene assembly produced invalid audio")


class ModelEventCollector(logging.Handler):
    """Mirror safe model events to stdout and retain aggregate evidence."""

    def __init__(self, event_log_path: Optional[Path] = None) -> None:
        super().__init__(level=logging.INFO)
        self.events: List[Dict[str, Any]] = []
        self._event_log = (
            event_log_path.open("a", encoding="utf-8") if event_log_path is not None else None
        )

    def emit(self, record: logging.LogRecord) -> None:
        event = getattr(record, "model_event", None)
        if not isinstance(event, dict):
            return
        self.events.append(dict(event))
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        sys.stdout.write(line)
        sys.stdout.flush()
        if self._event_log is not None:
            self._event_log.write(line)
            self._event_log.flush()

    def close(self) -> None:
        if self._event_log is not None:
            self._event_log.close()
            self._event_log = None
        super().close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_error(error: BaseException) -> Dict[str, Any]:
    try:
        from src.observability.model_telemetry import classify_model_error, sanitize_error_message

        details: Dict[str, Any] = {
            "error_kind": classify_model_error(error),
            "error_message": sanitize_error_message(error),
        }
        if details["error_kind"] == "provider_capacity":
            details.update(provider_code="2056", retryable=False)
        return details
    except Exception:
        # Startup failures must still produce a report, without raw error text.
        return {"error_kind": "unknown", "error_message": type(error).__name__}


def _checked_delivery(check: Dict[str, Any]) -> Dict[str, Any]:
    """Saving and reloading a playable fallback is not a real-model delivery."""
    if check.get("name") != "daily_opening_delivery" or check.get("outcome") != "passed":
        return check
    details = check.get("details")
    if not isinstance(details, dict):
        details = {}
    mode = details.get("delivery_mode")
    if mode == "safe_first_day":
        reason = "daily_opening_used_safe_fallback"
    elif mode != "model":
        reason = "daily_opening_source_unknown"
    elif details.get("option_source") == "includes_local":
        reason = "daily_opening_used_local_options"
    elif details.get("option_source") != "model":
        reason = "daily_opening_option_source_unknown"
    elif details.get("persisted") is not True:
        reason = "daily_opening_persistence_unconfirmed"
    else:
        return check
    return {**check, "outcome": "failed", "error_kind": reason, "error_message": reason}


def _check(
    checks: List[Dict[str, Any]],
    name: str,
    provider: str,
    model: str,
    callback: Callable[[], Dict[str, Any]],
) -> None:
    started = time.monotonic()
    result: Dict[str, Any] = {
        "name": name,
        "provider": provider,
        "model": model,
        "outcome": "failed",
    }
    try:
        details = callback()
        if details:
            result["details"] = details
        result["outcome"] = "passed"
    except Exception as error:
        result.update(_safe_error(error))
    result["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
    result = _checked_delivery(result)
    checks.append(result)
    print(json.dumps({"smoke_check": result}, ensure_ascii=False), flush=True)


def _require_real_credentials() -> None:
    if os.getenv("MODEL_SMOKE_ENABLED") != "1":
        raise RuntimeError("MODEL_SMOKE_ENABLED=1 is required")
    required = ("OPENAI_API_KEY", "MINIMAX_API_KEY")
    for name in required:
        value = os.getenv(name, "").strip()
        if not value or value.lower() in {"dummy", "test-key", "dummy-key-for-testing"}:
            raise RuntimeError(f"{name} must be a real provider secret")
    if any(token in os.getenv(name, "").lower() for name in required for token in ("dummy", "test-key")):
        raise RuntimeError("deterministic or dummy provider credentials are forbidden")
    if os.getenv("E2E_DETERMINISTIC_STORY", "0").lower() in {"1", "true", "yes", "on"}:
        raise RuntimeError("E2E_DETERMINISTIC_STORY must be disabled for model smoke")
    if os.getenv("MINIMAX_E2E_LOCAL_AUDIO", "0").lower() in {"1", "true", "yes", "on"}:
        raise RuntimeError("MINIMAX_E2E_LOCAL_AUDIO must be disabled for model smoke")
    if os.getenv("MINIMAX_E2E_LOCAL_IMAGE", "0").lower() in {"1", "true", "yes", "on"}:
        raise RuntimeError("MINIMAX_E2E_LOCAL_IMAGE must be disabled for model smoke")


def _configure_safe_logging(event_log_path: Optional[Path] = None) -> ModelEventCollector:
    from config.logging_config import setup_logging
    from src.observability.model_telemetry import configure_model_logging

    setup_logging(log_level=os.getenv("LOG_LEVEL", "INFO"), log_to_file=False, json_output=True)
    model_logger = configure_model_logging()
    if event_log_path is not None:
        event_log_path.parent.mkdir(parents=True, exist_ok=True)
    collector = ModelEventCollector(event_log_path)
    for handler in model_logger.handlers[:]:
        model_logger.removeHandler(handler)
        handler.close()
    model_logger.addHandler(collector)
    return collector


def _english_words(text: str) -> int:
    from src.ai.budgets import measure_narrative_length

    return measure_narrative_length(text, "en")


# Evaluate the rendered sentence boundaries without changing the text
# supplied to the follow-up request. An unmatched marker is not a closer.
_EMPHASIS = re.compile(
    r"(?<![\w*_\\])(?P<marker>\*{1,2}|_{1,2})(?![\s*_])"
    r"(?P<content>[^*_\r\n]+?)(?<!\s)(?P=marker)(?![\w*_])"
)
_SENTENCE_END = re.compile(r"""[.!?]+["”’')\]]*(?=\s|$)""")


def _english_fixture_issue(text: str, *, opening: bool) -> str:
    """Check the fixed release fixture only. Never put generated text in the report."""
    size = _english_words(text)
    text = _EMPHASIS.sub(r"\g<content>", text)
    if opening:
        # A sealed letter beside an open observatory would miss the assignment.
        first = _SENTENCE_END.split(text, maxsplit=1)[0]
        if not re.search(r"\btravell?er\b", first, re.I) or not re.search(
            r"\bsealed\s+observatory\b", first, re.I
        ):
            return "opening_topic"
        if not 60 <= size <= 90:
            return "opening_length"
    elif not 1 <= size <= 40:
        return "continuation_length"
    ends = list(_SENTENCE_END.finditer(text))
    if not ends or ends[-1].end() != len(text):
        return "opening_incomplete" if opening else "continuation_incomplete"
    if not opening and len(ends) != 2:
        return "continuation_sentences"
    return ""


def _generate_english_fixture(generator: Any, retries: list[str], *, story: str = "") -> str:
    opening = not story
    if opening:
        prompt = (
            "Write a fictional opening in 60-90 words about a traveler finding a sealed observatory. "
            'Include both "traveler" and "sealed observatory" in the first sentence. Aim for 75 words. '
            "End on a complete sentence. Return only the story text."
        )
        system = "You are a production story writer. Do not mention this test."
    else:
        prompt = (
            "Continue this opening in two complete sentences, using at most 40 words in total. "
            "Aim for 12 words per sentence. Keep the observatory setting. Return only the continuation.\n\n" + story
        )
        system = "You are continuing a production story."

    def sample(request: str) -> str:
        result = generator.generate_completion(
            request,
            system_prompt=system,
            language="en",
            retry_count=1,
            max_tokens=512 if opening else 256,
            thinking=False,
        )
        return str(result or "").strip()

    def observe_fixture(text: str, issue: str) -> None:
        from src.observability.story_policy_shadow import observe_story

        observe_story(
            text, entry="smoke_opening" if opening else "smoke_continuation", phase="fixture",
            old_action="reject" if issue else "accept", language="en", owner=generator,
        )

    text = sample(prompt)
    issue = _english_fixture_issue(text, opening=opening)
    observe_fixture(text, issue)
    if not issue:
        return text
    # Retry just this stage once, keeping the accepted opening for a continuation.
    retries.append(issue)
    correction = (
        'Start with the traveler discovering a "sealed observatory". '
        'Write five sentences of about 15 words each (70 to 80 words total).'
        if opening else "Write exactly two short sentences of about 12 words each."
    )
    text = sample(f"Try again. {correction} Finish each sentence with punctuation.\n\n{prompt}")
    issue = _english_fixture_issue(text, opening=opening)
    observe_fixture(text, issue)
    if issue:
        raise ValueError(issue)
    return text


class InterfaceOptionError(ValueError):
    """A final choice instructs the reader to use a game control."""


def _check_option_actions(options: List[Any]) -> None:
    from src.ai.story_cache import is_interface_option

    if any(is_interface_option(option.text) for option in options):
        raise InterfaceOptionError


def _run_text_checks(generator: Any) -> Dict[str, Any]:
    from src.ai.provider_attempts import provider_deadline
    from src.observability.request_context import RequestContext, request_context

    context = RequestContext(
        request_id=f"{FIXTURE_PREFIX}-{uuid.uuid4().hex}",
        operation_id=f"{FIXTURE_PREFIX}:text",
        feature="release_model_smoke",
    )
    # Opening, continuation, revisions, options and JSON share one wall-clock limit.
    # A per-call request_deadline would also disable ordinary transport retries.
    with request_context(context), provider_deadline(time.monotonic() + 180):
        retries: list[str] = []
        story = _generate_english_fixture(generator, retries)
        continuation = _generate_english_fixture(generator, retries, story=story)
        options = generator.generate_options_only(
            story_description=story,
            player_state={"week": 0, "age": 22, "energy": 70, "mood": 60, "knowledge": 50},
            character_settings={"name": "Release Smoke Traveler"},
            language="en",
            retry_count=1,
            allow_contextual_fallback=False,
        )
        if options is None or len(options.options) != 3:
            raise ValueError("invalid options structure")
        if any(not option.text.strip() or not isinstance(option.effects, dict) for option in options.options):
            raise ValueError("option constraint validation failed")
        _check_option_actions(options.options)
        parsed = generator.generate_completion_json(
            'Return exactly this JSON shape with a boolean ok field and one short item: '
            '{"ok": true, "items": ["ready"]}.',
            system_prompt="Return valid JSON only.",
            max_tokens=120,
            thinking=False,
        )
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            raise ValueError("invalid JSON output")
    return {
        "story_nonempty": True,
        "opening_words": _english_words(story),
        "opening_topic_matched": True,
        "quality_retries": retries,
        "continuation_nonempty": True,
        "continuation_words": _english_words(continuation),
        "options": len(options.options),
        "json_ok": True,
    }


def _run_story_origin_check(generator: Any, collector: ModelEventCollector) -> Dict[str, Any]:
    from src.game.character_creation import CharacterCreator
    from src.observability.request_context import RequestContext, request_context

    class CountingGenerator:
        def __init__(self, delegate: Any) -> None:
            self.delegate = delegate
            self.calls = 0

        def generate_completion_json(self, **kwargs: Any) -> Any:
            self.calls += 1
            return self.delegate.generate_completion_json(**kwargs)

    counted = CountingGenerator(generator)
    event_start = len(collector.events)
    context = RequestContext(
        request_id=f"{FIXTURE_PREFIX}-{uuid.uuid4().hex}",
        operation_id=f"{FIXTURE_PREFIX}:story-origin",
        feature="release_model_smoke",
    )
    with request_context(context):
        origin = CharacterCreator(ai_generator=counted, language="zh").generate_story_origin(
            player_name="Release Smoke Traveler",
            life_vision="我想在2026年8月13日从上海开始做设计工作，开局28岁。",
            previous_settings={},
        )
    if origin["start_date"] != "2026-08-13" or origin["starting_age"] != 28:
        raise ValueError("story_origin_constraints_mismatch")
    if counted.calls != 1:
        raise RuntimeError("story_origin_repeated_provider_call")
    provider_events = [
        event for event in collector.events[event_start:]
        if event.get("operation_id") == context.operation_id
        and event.get("phase") == "provider"
    ]
    if len(provider_events) != 1 or provider_events[0].get("outcome") != "success":
        raise RuntimeError("story_origin_provider_attempts_invalid")
    if provider_events[0].get("finish_reason") == "length":
        raise RuntimeError("story_origin_provider_truncated")
    if provider_events[0].get("finish_reason") != "stop":
        raise RuntimeError("story_origin_provider_finish_reason_invalid")
    return {"provider_calls": 1, "constraints_matched": True}


def _run_story_import_check(generator: Any, collector: ModelEventCollector) -> Dict[str, Any]:
    """Original two-chapter fixture only. No production manuscript or membership is used."""
    from src.game.daily_generation_intent import is_complete_daily_event
    from src.observability.request_context import RequestContext, request_context
    from src.services.story_import.narrative import analyze, write_opening
    from src.services.story_import.source import Chapter

    start = len(collector.events)
    context = RequestContext(
        request_id=f"{FIXTURE_PREFIX}-{uuid.uuid4().hex}",
        operation_id=f"{FIXTURE_PREFIX}:story-import",
        feature="release_model_smoke",
    )
    carry = "周叔说：“明天有人来收钥匙，"
    chapters = [
        Chapter("第一章 渡口", "我叫阿禾，今年二十六岁，是回水渡的售票员。父亲失踪那年，我在账本里夹了一张缺了角的船票。"),
        Chapter("第二章 末班", "今晚是我值的最后一个夜班。我翻到那一页，票角竟然完好无损。铁闸外，接班的周叔敲了三下。\n\n" + carry),
    ]
    with request_context(context):
        draft = analyze(chapters, client=generator.ai_client, pdf=True)
        saved = write_opening(draft, client=generator.ai_client)
    calls = [
        e for e in collector.events[start:]
        if e.get("phase") == "provider" and e.get("operation_id") == context.operation_id
    ]
    if len(calls) < 2 or any(
        e.get("outcome") != "success" or e.get("finish_reason") != "stop" for e in calls
    ):
        raise RuntimeError("import_provider_delivery_invalid")
    event = saved["current_event_data"]
    if (
        saved["player_name"] != "阿禾" or saved["age"] != 26
        or "周叔" not in saved["characters"] or "回水渡" not in saved["landmarks"]
        or saved["prior_narrative"]["perspective"] != "first"
        or not is_complete_daily_event(event) or not event["event_description"].startswith(carry)
        or event["event_description"].count(carry) != 1
        or sum(bool(o["likely_choice"]) for o in event["options"]) != 1
    ):
        raise ValueError("import_continuity_mismatch")
    return {"provider_calls": len(calls), "chapters": len(draft["chapters"]),
            "opening_chars": len(event["event_description"]), "options": len(event["options"]),
            "continuity_matched": True}


def _run_daily_opening_check(generator: Any, artifact_dir: Path, base_url: Optional[str]) -> Dict[str, Any]:
    """Exercise the real daily generator and durable save/reload used by play."""
    from src.ai.provider_attempts import ProviderAttempts
    from src.ai.budgets import measure_narrative_length, resolve_narrative_budget
    from src.ai.story_generator import StoryGenerator
    from src.ai.harness.quality_level import QualityLevel
    from src.api.deps import create_token
    from src.database.db import GameDatabase
    from src.game.daily_timeline import build_daily_timeline
    from src.game.game_loop import GameLoop
    from src.game.state import PlayerState
    from src.observability.diagnostics import diagnostic_context
    from src.observability.story_delivery import delivery_scope

    # Isolate MASTER tier settings while sharing the configured real provider.
    generator = copy.copy(generator)
    generator.quality_level = "master"
    generator.story_gen = StoryGenerator(generator.ai_client, quality_level=QualityLevel.MASTER)
    if not generator.story_gen._harness_enabled:
        raise RuntimeError("daily_opening_harness_disabled")
    user_id, game_id = _create_owned_fixture(language="zh", constraint_level="master")
    database = GameDatabase()
    state = PlayerState(
        player_name="于谦", life_vision="占领蒙古", age=23,
        character_settings={
            "name": "于谦", "life_vision": "占领蒙古",
            "era": {"era_description": "明永乐十九年"},
            "relationships": {"key_people": []},
        },
        timeline=build_daily_timeline(start_date="1421-04-15", day_index=0), timeline_version=2,
    )
    loop = GameLoop(language="zh", ai_generator=generator, quality_level="master")
    loop.load_game(state.to_dict())
    loop.game_id = game_id
    calls = 0
    deadline = time.monotonic() + 180
    original_call = generator.ai_client.call

    def bounded_call(**kwargs: Any) -> Any:
        nonlocal calls
        remaining = deadline - time.monotonic()
        if calls >= 8 or remaining <= 0:
            raise TimeoutError("daily opening smoke budget exhausted")
        # One client call can send several requests. Share the existing
        # physical allowance with continuations and preserve stricter owners.
        attempts = kwargs.get("_attempts")
        if attempts is None:
            attempts = ProviderAttempts(kwargs.get("model") or generator.ai_client.model)
            kwargs["_attempts"] = attempts
        before = attempts.sent
        ceiling = before + (8 - calls)
        if attempts.limit is None or attempts.limit > ceiling:
            attempts.limit = ceiling
        kwargs["request_timeout"] = min(float(kwargs.get("request_timeout") or 45), remaining)
        kwargs["request_deadline"] = min(float(kwargs.get("request_deadline") or deadline), deadline)
        try:
            return original_call(**kwargs)
        finally:
            # Failed sends count too. A refusal before dispatch consumes nothing.
            calls += attempts.sent - before

    generator.ai_client.call = bounded_call
    try:
        with diagnostic_context(user_id=user_id, game_id=game_id, feature="release_model_smoke",
                                operation_id=f"{FIXTURE_PREFIX}:daily:{uuid.uuid4().hex}"), delivery_scope(loop) as delivery:
            delivery.smoke_drafts = []
            event = loop.generate_round_event(force_regenerate=True)
            if event is None:
                raise ValueError("daily_opening_missing")
            delivery_mode = "model"
            if event.delivery_notice is not None:
                if event.delivery_notice.code != "SAFE_FIRST_DAY_FALLBACK":
                    raise ValueError("daily_opening_unexpected_fallback")
                delivery_mode = "safe_first_day"
            if not event.event_id or event.story_date != "1421-04-15" or len(event.options) != 3:
                raise ValueError("daily_opening_contract_invalid")
            if not all(option.text.strip() for option in event.options):
                raise ValueError("daily_opening_options_empty")
            _check_option_actions(event.options)
            paragraphs = [p for p in event.event_description.split("\n\n") if p.strip()]
            if not paragraphs:
                raise ValueError("daily_opening_body_missing")
            limit = resolve_narrative_budget("round", "generate", "master", "zh").length.target_max
            units = measure_narrative_length(event.event_description, "zh")
            if units > limit:
                raise ValueError("daily_opening_too_long")
            if not database.save_game_progress(game_id, loop.player_state):
                raise RuntimeError("daily_opening_save_failed")
            reloaded = database.load_saved_game(game_id, user_id)
            if not reloaded or reloaded.get("current_event_data") != event.model_dump():
                raise RuntimeError("daily_opening_readback_mismatch")
            if database.load_saved_game(game_id, user_id + 1000000) is not None:
                raise RuntimeError("daily_opening_ownership_failed")
            if base_url:
                request = Request(f"{base_url.rstrip('/')}/api/games/{game_id}",
                                  headers={"Authorization": f"Bearer {create_token(user_id)}"})
                with urlopen(request, timeout=30) as response:  # nosec B310 - isolated smoke API
                    loaded = json.loads(response.read())
                if loaded.get("current_event") != event.model_dump():
                    raise RuntimeError("daily_opening_api_readback_mismatch")
            # Isolated test-account credential: private local handoff only, never evidence/logs.
            artifact_dir.mkdir(parents=True, exist_ok=True)
            session_path = artifact_dir / "smoke-browser-session.json"
            descriptor = os.open(session_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"game_id": game_id, "auth_token": create_token(user_id)}, handle)
            # The final candidate can keep model prose while filling just one
            # missing slot locally. A provider retry alone says nothing about it.
            counts = delivery.counts
            option_source = "unknown"
            if counts.option_fallback is True:
                option_source = "includes_local"
            elif counts.option_fallback is False and counts.option_calls > 0:
                option_source = "model"
            delivery.finish("delivered")
            return {"game_id": game_id, "event_id": event.event_id, "persisted": True,
                    "option_source": option_source,
                    "options": len(event.options), "paragraphs": len(paragraphs), "provider_calls": calls,
                    "quality_level": generator.story_gen.quality_level.value, "story_date": event.story_date,
                    "drafts": delivery.smoke_drafts,
                    "story_units": units, "story_limit": limit, "delivery_mode": delivery_mode}
    finally:
        generator.ai_client.call = original_call
        loop.shutdown()


def _create_owned_fixture(*, language: str = "en", constraint_level: str = "expert") -> tuple[int, int]:
    from src.database.models import Game, SessionLocal, User

    with SessionLocal() as session:
        user = User(private_id=uuid.uuid4().hex, public_id=uuid.uuid4().hex[:8],
                    display_name="Release Smoke Traveler")
        session.add(user)
        session.flush()
        game = Game(user_id=user.user_id, language=language, constraint_level=constraint_level, initial_state={})
        session.add(game)
        session.commit()
        return int(user.user_id), int(game.game_id)


def _read_owned_resource(base_url: str, resource_path: str, user_id: int) -> None:
    from src.api.deps import create_token

    request = Request(
        f"{base_url.rstrip('/')}{resource_path}",
        headers={"Authorization": f"Bearer {create_token(user_id)}"},
    )
    with urlopen(request, timeout=20) as response:  # nosec B310 - isolated smoke API
        if response.status != 200 or not response.read(32):
            raise IOError("generated resource is not accessible")


def _run_image_check(generator: Any, storage_dir: Path, base_url: Optional[str]) -> Dict[str, Any]:
    from src.database.models import Image, SessionLocal
    from src.observability.request_context import RequestContext, request_context
    from src.services.image_storage import ImageStorageService

    with request_context(
        RequestContext(
            request_id=f"{FIXTURE_PREFIX}-{uuid.uuid4().hex}",
            operation_id=f"{FIXTURE_PREFIX}:image",
            feature="release_model_smoke",
        )
    ):
        image_bytes, _ = generator.generate_image(
            "A simple red paper kite against a clear blue sky, minimal composition.",
            size="1024*1024",
            extra_params={"response_format": "base64"},
        )
        if not image_bytes:
            raise ValueError("empty image output")
        user_id, game_id = _create_owned_fixture()
        storage = ImageStorageService(storage_type="local", local_path=storage_dir)
        storage_path, storage_type = storage.save_image(
            image_bytes,
            game_id=game_id,
            image_type="release_smoke",
            entity_name="fixed-fixture",
        )
        if storage_type != "local" or not storage.image_exists(storage_path, storage_type):
            raise IOError("image was not persisted")
        loaded = storage.get_image_data(storage_path, storage_type)
        if not loaded:
            raise IOError("persisted image could not be read")
        resource_path = storage.get_image_url(storage_path, storage_type)
        with SessionLocal() as session:
            row = Image(game_id=game_id, image_type="release_smoke", entity_name="fixed-fixture",
                        prompt_text="Fixed synthetic kite fixture", storage_path=storage_path,
                        storage_type=storage_type)
            session.add(row)
            session.commit()
            session.refresh(row)
            if row.storage_path != storage_path:
                raise IOError("image database persistence failed")
        if base_url:
            _read_owned_resource(base_url, resource_path, user_id)
    return {"bytes": len(image_bytes), "persisted": True, "resource_accessible": bool(base_url)}


def _run_tts_check(
    provider: Any, base_url: Optional[str] = None, collector: Optional[ModelEventCollector] = None,
) -> Dict[str, Any]:
    from src.api.schemas import StoryVoiceReadingRequest
    from src.database.models import GeneratedVoiceAsset, SessionLocal
    from src.services.story_voice_reading import StoryVoiceReadingService, normalize_text_hash
    from src.services.story_voice_repository import StoryVoiceReadingRepository
    from src.observability.request_context import RequestContext, request_context

    with request_context(
        RequestContext(
            request_id=f"{FIXTURE_PREFIX}-{uuid.uuid4().hex}",
            operation_id=f"{FIXTURE_PREFIX}:tts",
            feature="release_model_smoke",
        )
    ):
        user_id, game_id = _create_owned_fixture()
        text = "旅人推开观星台的门，星光照亮了桌上的地图。"
        with SessionLocal() as session:
            service = StoryVoiceReadingService(StoryVoiceReadingRepository(session), provider=provider)
            queued = service.request_reading(user_id, StoryVoiceReadingRequest(context={
                "source_type": "current_story", "game_id": game_id, "week": 1,
                "round_number": 1, "stage": "event", "attempt_id": "release-smoke",
                "text_hash": normalize_text_hash(text), "text": text,
            }))
            start = len(collector.events) if collector is not None else 0
            completed = service.process_job(user_id, int(queued.job_id))
            if completed.status != "ready" or completed.asset_id is None:
                # The job returns a safe generic failure. Only recover a business
                # code from the last provider event of this exact job invocation.
                if (collector is not None and completed.status == "failed"
                        and completed.error_code == "tts_generation_failed"):
                    terminal = next((
                        event for event in reversed(collector.events[start:])
                        if event.get("job_type") == "voice" and event.get("job_id") == queued.job_id
                        and event.get("provider") == "minimax" and event.get("phase") == "provider"
                    ), {})
                    if (terminal.get("outcome") == "failure" and terminal.get("provider_code") == "2056"
                            and terminal.get("error_kind") == "provider_capacity"):
                        from src.services.minimax_story_tts_provider import MiniMaxBusinessError

                        raise MiniMaxBusinessError(2056)
                raise RuntimeError("production scene narration job did not finish ready")
            asset = session.query(GeneratedVoiceAsset).filter_by(asset_id=completed.asset_id).one()
            if asset.status != "ready" or not provider.is_valid_cached_asset(asset.storage_path):
                raise ValueError("persisted narration audio is not playable")
            if base_url:
                _read_owned_resource(base_url, asset.storage_path, user_id)
            duration_ms = int(asset.duration_ms)
            word_cue_count = sum(len(segment.word_cues) for segment in completed.segments)
    return {
        "duration_ms": duration_ms, "persisted": True, "playable": True, "job_status": "ready",
        "word_cue_count": word_cue_count,
    }


def _run_projection_check(generator: Any, collector: ModelEventCollector) -> Dict[str, Any]:
    """Settle one day before extraction, then require its projection in the saved game."""
    from src.ai.models import EventOption, GameEvent
    from src.database.models import DailyWorldProjection, DailyWorldProjectionAttempt, SessionLocal
    from src.database.singletons import get_game_db
    from src.game.daily_timeline import build_daily_timeline
    from src.game.round.daily_choice_processor import DailyChoiceProcessor
    from src.game.state import PlayerState
    from src.game.world_projection_schema import compute_projection_source_hash
    from src.game.world_projection_state import apply_world_projection_patch
    from src.services.daily_world_projection import DailyWorldProjectionService

    database = get_game_db()
    user_id, game_id = _create_owned_fixture()
    timeline = build_daily_timeline(start_date="2099-01-01", day_index=0)
    event = GameEvent(
        story_date=timeline["current_date"],
        event_description="The traveler opens the observatory and records a new star map.",
        options=[
            EventOption(text="Record the map", effects={}),
            EventOption(text="Leave the observatory", effects={}),
        ],
    )
    state = PlayerState.from_dict(
        {
            "player_name": "Release Smoke Traveler",
            "timeline": timeline,
            "timeline_version": 2,
            "current_event_data": event.model_dump(),
        }
    )
    if not database.save_game_progress(game_id, state):
        raise RuntimeError("daily_projection_source_save_failed")

    # A single reservation must cover exactly one physical request, including
    # SDK retries. Keep the deadline local to this smoke check.
    bounded = copy.copy(generator)
    bounded.summary_gen = copy.copy(generator.summary_gen)
    bounded.summary_gen.client = copy.copy(generator.ai_client)
    bounded.summary_gen.client.call_json = partial(
        generator.ai_client.call_json, request_deadline=time.monotonic() + 60
    )
    service = DailyWorldProjectionService(
        extractor=lambda story, options, tracked: bounded.extract_daily_world_projection(
            story, list(options), tracked, language="en", retry_count=1
        ),
        claim_limit=1,
    )
    service.ensure_world_projection(game_id, event, state)
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: state,
        current_event_getter=lambda: GameEvent.model_validate(state.current_event_data),
        current_event_setter=lambda value: setattr(
            state, "current_event_data", value.model_dump() if value else None
        ),
        game_id_getter=lambda: game_id,
        language_getter=lambda: "en",
        projection_lookup=service.lookup_choice_projection,
    )
    processor.make_choice(
        event_id=event.event_id,
        revision=event.revision,
        option_index=0,
        persist_callback=lambda candidate: database.save_game_progress(game_id, candidate),
    )
    if service.run_once() != 1:
        raise RuntimeError("daily_projection_claim_failed")

    with SessionLocal() as session:
        projection = session.query(DailyWorldProjection).filter_by(game_id=game_id).one()
        attempt = session.query(DailyWorldProjectionAttempt).filter_by(game_id=game_id).one()
        if (
            attempt.projection_id != projection.projection_id
            or attempt.outcome != "success"
            or attempt.finished_at is None
            or projection.attempt_count != 1
        ):
            raise RuntimeError("daily_projection_attempt_failed")
        operation = (
            f"daily-world-projection:{game_id}:{projection.projection_id}:{attempt.attempt_id}"
        )
        calls = [
            entry
            for entry in collector.events
            if entry.get("operation_id") == operation and entry.get("phase") == "provider"
        ]
        if (
            len(calls) != 1
            or calls[0].get("outcome") != "success"
            or calls[0].get("finish_reason") != "stop"
        ):
            raise RuntimeError("daily_projection_provider_attempt_invalid")
        if (
            projection.status != "applied"
            or projection.applied_at is None
            or not isinstance(projection.story_patch_json, dict)
            or not isinstance(projection.option_patches_json, dict)
        ):
            raise RuntimeError("daily_projection_not_applied")

        saved = database.load_saved_game(game_id, user_id)
        if not saved:
            raise RuntimeError("daily_projection_readback_missing")
        restored = PlayerState.from_dict(saved)
        identity = {
            "event_id": event.event_id,
            "revision": event.revision,
            "day_index": 0,
            "source_hash": compute_projection_source_hash(event.event_description, event.options),
        }
        (record,) = restored.day_history
        layer = restored.world_projection_state
        next_day = build_daily_timeline(start_date=event.story_date, day_index=1)
        expected_record = {
            "event_id": event.event_id,
            "revision": event.revision,
            "day_index": 0,
            "story_date": event.story_date,
            "event_description": event.event_description,
            "options": [option.model_dump() for option in event.options],
            "choice_option_index": 0,
            "choice": event.options[0].text,
            "world_projection_id": projection.projection_id,
            "world_projection_status": "applied",
            "world_projection_identity": identity,
        }
        if (
            restored.timeline != next_day
            or any(record.get(key) != value for key, value in expected_record.items())
            or layer["applied_through_day_index"] != 0
            or layer["applied_sources"] != [{**identity, "option_index": 0}]
        ):
            raise RuntimeError("daily_projection_readback_mismatch")

        # Replay on an isolated copy only as an oracle for the materialized
        # fields. Never repair the persisted state on behalf of the worker.
        expected = state.model_copy(deep=True)
        apply_world_projection_patch(expected, projection, 0)
        if layer["world"] != expected.world_projection_state["world"]:
            raise RuntimeError("daily_projection_world_mismatch")
        return {
            "projection_status": projection.status,
            "attempt_outcome": attempt.outcome,
            "provider_calls": len(calls),
            "state_reloaded": True,
        }


def _build_report(
    checks: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    started_at: str,
) -> Dict[str, Any]:
    """Build the stable, payload-free report consumed by CI and Playwright."""

    checks = [_checked_delivery(check) for check in checks]
    fallback_events = [event for event in events if event.get("fallback_from")]
    failed_events = [event for event in events if event.get("outcome") == "failure"]
    provider_failures = [event for event in failed_events if event.get("phase") == "provider"]
    unknown_events = [event for event in failed_events if event.get("error_kind") == "unknown"]
    warnings: List[str] = []
    errors: List[str] = []
    capacity_failures = [event for event in provider_failures if event.get("error_kind") == "provider_capacity"]
    if capacity_failures:
        errors.append("provider_capacity_exhausted")
    if len(provider_failures) > len(capacity_failures) and not unknown_events:
        warnings.append("provider_retry_observed")
    daily = [check for check in checks if check.get("name") == "daily_opening_delivery"]
    if any(isinstance(check.get("details"), dict) and check["details"].get("delivery_mode") == "safe_first_day"
           for check in daily):
        errors.append("daily_opening_used_safe_fallback")
    for reason in ("daily_opening_source_unknown", "daily_opening_used_local_options",
                   "daily_opening_option_source_unknown", "daily_opening_persistence_unconfirmed"):
        if any(check.get("error_kind") == reason for check in daily):
            errors.append(reason)
    if fallback_events:
        errors.append("fallback_requires_manual_confirmation")
    if unknown_events:
        errors.append("unclassified_model_error")
    if not all(check.get("outcome") == "passed" for check in checks):
        errors.append("one_or_more_smoke_checks_failed")

    status = "passed" if not errors else "failed"
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": status,
        "started_at": started_at,
        "finished_at": _utc_now(),
        "fixture": FIXTURE_PREFIX,
        "checks": checks,
        "warnings": sorted(set(warnings)),
        "errors": sorted(set(errors)),
        "model_events": {
            "count": len(events),
            "success_count": sum(event.get("outcome") == "success" for event in events),
            "failure_count": len(failed_events),
            "fallback_count": len(fallback_events),
            "unknown_error_count": len(unknown_events),
        },
    }


def run(
    report_path: Path,
    artifact_dir: Path,
    base_url: Optional[str],
    event_log_path: Optional[Path] = None,
) -> int:
    _require_real_credentials()
    _check_audio_runtime()

    from src.ai.generator import EventGenerator
    from src.ai.image_generator import ImageGenerator
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider

    report_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    collector = _configure_safe_logging(event_log_path)
    checks: List[Dict[str, Any]] = []
    started_at = _utc_now()
    generator = EventGenerator(use_cache=False)
    image_generator = ImageGenerator()
    tts_provider = MiniMaxTTSProvider()

    _check(checks, "text_generation_and_constraints", "openai-compatible", generator.ai_client.model, lambda: _run_text_checks(generator))
    _check(checks, "daily_opening_delivery", "openai-compatible", generator.ai_client.model, lambda: _run_daily_opening_check(generator, artifact_dir, base_url))
    _check(checks, "story_origin_generation", "openai-compatible", generator.ai_client.model, lambda: _run_story_origin_check(generator, collector))
    _check(checks, "story_import_continuation", "openai-compatible", generator.ai_client.model, lambda: _run_story_import_check(generator, collector))
    _check(checks, "image_generation_persistence_and_resource", "minimax", image_generator.model, lambda: _run_image_check(image_generator, artifact_dir / "images", base_url))
    _check(checks, "tts_generation_persistence_and_playability", "minimax", tts_provider.model, lambda: _run_tts_check(tts_provider, base_url, collector))
    _check(checks, "daily_world_projection_persistence", "openai-compatible", generator.ai_client.model, lambda: _run_projection_check(generator, collector))

    report = _build_report(checks, collector.events, started_at)
    status = report["status"]
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if status == "passed" else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, default=Path("smoke-summary.json"))
    parser.add_argument("--artifact-dir", type=Path, default=Path("model-smoke-artifacts"))
    parser.add_argument("--events", type=Path, default=None)
    parser.add_argument("--base-url", default=os.getenv("MODEL_SMOKE_BASE_URL"))
    args = parser.parse_args()
    try:
        return run(args.report, args.artifact_dir, args.base_url, args.events)
    except Exception as error:
        report = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "status": "failed",
            "started_at": _utc_now(),
            "finished_at": _utc_now(),
            "fixture": FIXTURE_PREFIX,
            "checks": [],
            "warnings": [],
            "errors": ["smoke_runner_failed"],
            "runner_error": _safe_error(error),
            "model_events": {"count": 0, "success_count": 0, "failure_count": 0, "fallback_count": 0, "unknown_error_count": 0},
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
