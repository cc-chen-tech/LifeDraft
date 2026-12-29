"""Real SDK, SQLite and both logging formats, with private synthetic markers."""
from __future__ import annotations

import io
import json
import logging
import random
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, Union

import openai
import pytest

from config.feature_flags import reset_features, set_feature
from config.logging_config import setup_logging
from scripts.model_smoke import _create_owned_fixture
from src.ai.generator import EventGenerator
from src.ai.image_client import ImageClient
from src.ai.models import GameEvent
from src.ai.option_generator import OptionGenerator
from src.ai.quick_validator import quick_validate_story
from src.api.routers.gameplay.sse_helpers import _run_event_generation_operation
from src.api.services.event_generation_operation import EventGenerationKey, EventGenerationOperation
from src.api.session_store import GameLoopSession
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.narrative_manager import NarrativeManager
from src.game.state import PlayerState
from src.observability.model_telemetry import configure_model_logging

pytestmark = pytest.mark.integration

_STORY = (
    "于谦推开北城门的木窗，重新展开那幅暗纹朱砂舆图。云层压得很低，巷口响起急促的脚步声。"
    "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
    "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
)
_OPTIONS = json.dumps({"options": [
    {"text": "查验青铜铭牌", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "持剑下楼查看", "effects": {"energy": -1}},
    {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
]}, ensure_ascii=False)
_JUDGE = '{"issues":[],"should_retry":false}'
_EFFECTS = '{"mood":1,"knowledge":0,"energy":0}'
_SUMMARY = '{"summary":"守军巡查粮道。","facts":[],"dynamic_facts":[],"event_concluded":true}'
_PERSON, _USER, _MODEL = "陆绛绡", "红杉河畔遗失的钥匙", "PrivateReplyBirch918"
_KEY = "SyntheticKeyRill793"
_PRIVATE = (_KEY, "暗纹朱砂舆图", "青铜铭牌", _PERSON, _USER, _MODEL, "PrivateFinch317", "于谦")


@pytest.fixture
def logs(tmp_path: Path) -> Iterator[Path]:
    root, model = logging.getLogger(), logging.getLogger("model")
    levels = {log: log.level for log in (
        root, model, logging.getLogger("httpx"), logging.getLogger("urllib3"), logging.getLogger("openai")
    )}
    previous = root.handlers, model.handlers, model.propagate
    root.handlers, model.handlers = [], []
    try:
        with redirect_stdout(io.StringIO()):
            setup_logging("DEBUG", log_file=str(tmp_path / "app.jsonl"), json_output=True)
            root.addHandler(logging.FileHandler(tmp_path / "plain.log", encoding="utf-8"))
            configure_model_logging(stream=io.StringIO(), log_file=tmp_path / "model.jsonl")
        yield tmp_path
    finally:
        for handler in root.handlers + model.handlers:
            handler.close()
        root.handlers, model.handlers, model.propagate = previous
        for log, level in levels.items():
            log.setLevel(level)


def _records(logs: Path, name: str = "app.jsonl") -> list[dict[str, Any]]:
    return [json.loads(row) for row in (logs / name).read_text().splitlines()]


def _private(logs: Path) -> None:
    leaks: list[tuple[str, int]] = []
    for filename in ("app.jsonl", "plain.log", "model.jsonl"):
        content = (logs / filename).read_text()
        leaks.extend(
            (filename, i) for i, text in enumerate(_PRIVATE)
            if text in content or json.dumps(text)[1:-1] in content
        )
    assert not leaks
    assert not any(r["logger"] == "model" for r in _records(logs))


@contextmanager
def _provider(*parts: Union[str, int, tuple[str, str], dict[str, Any]]) -> Iterator[EventGenerator]:
    replies = deque(parts)
    calls: list[bool] = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(bool(body.get("stream")))
            part = replies.popleft() if replies else 400
            if isinstance(part, dict):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(part).encode())
                return
            if isinstance(part, int):
                self.send_response(part)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": {"message": f"{_USER} {_KEY}", "code": _MODEL}}).encode())
                return
            text, reason = part if isinstance(part, tuple) else (part, "stop")
            streaming = body.get("stream")
            payload = json.dumps({
                "id": "local", "model": body["model"], "created": 1,
                "object": "chat.completion.chunk" if streaming else "chat.completion",
                "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
                "choices": [{
                    "index": 0, "finish_reason": reason,
                    "delta" if streaming else "message": {"role": "assistant", "content": text},
                }],
            })
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.end_headers()
            self.wfile.write((f"data: {payload}\n\ndata: [DONE]\n\n" if streaming else payload).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        with openai.OpenAI(
            api_key=_KEY, base_url=f"http://127.0.0.1:{server.server_port}/v1", max_retries=0
        ) as client:
            ai = EventGenerator(api_key="test", model="deepseek-v4-flash", use_cache=False, quality_level="expert")
            ai.ai_client.require_openai_client().close()
            ai.ai_client.client = client
            try:
                yield ai
                assert len(calls) == len(parts)
            finally:
                server.shutdown()
                worker.join(timeout=2)


@contextmanager
def _saved(ai: EventGenerator, daily: bool, current: bool) -> Iterator[tuple[Any, int, int]]:
    user, game_id = _create_owned_fixture(language="zh", constraint_level="expert")
    state = PlayerState.model_validate({
        "player_name": "于谦", "age": 25, "life_vision": _USER,
        "character_settings": {"name": "于谦", "era": {"year": 1421}, "age": {"age": 25}},
    })
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    if current:
        state.current_event_data = GameEvent(
            event_description="于谦正沿山路前往城楼。", event_id="source", revision=1,
            options=json.loads(_OPTIONS)["options"], story_date="1421-04-11" if daily else "",
        ).model_dump()
    db = get_game_db()
    assert db.save_game_progress(game_id, state)
    loop: Any = GameLoop(language="zh", ai_generator=ai, quality_level="expert")
    try:
        loop.load_game(db.load_saved_game(game_id, user))
        loop.game_id = game_id
        yield loop, game_id, user
    finally:
        loop.shutdown()


@pytest.fixture(autouse=True)
def isolated(db_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setitem(SessionLocal.kw, "bind", db_engine)
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    for flag in ("daily_recommended_prefetch", "daily_world_projection_v1", "model_fallback"):
        set_feature(flag, False)
    saved = random.getstate()
    random.seed(334)
    try:
        yield
    finally:
        random.setstate(saved)
        reset_features()
        db_engine.dispose()


def test_legacy_story_and_options_are_delivered_without_debug_previews(logs: Path) -> None:
    with _provider(_STORY, _OPTIONS) as ai, _saved(ai, daily=False, current=False) as (loop, _, _):
        event = ai.generate_event(
            loop.player_state.model_dump(), language="zh",
            character_settings=loop.player_state.character_settings,
        )
        assert event.event_description == _STORY and event.options[0].text == "查验青铜铭牌"
    _private(logs)
    assert len(_records(logs, "model.jsonl")) == 2


def test_validator_details_remain_usable_but_private(logs: Path) -> None:
    settings = {"family": {"family_members": [{"name": _PERSON, "status": "已故" + _USER}]}}
    result = quick_validate_story(_PERSON + "推门进来，把一份病历递给于谦。" + _STORY, settings)
    assert not result.passed and any(_PERSON in detail for detail in result.issues)
    event = GameEvent(event_description=_STORY, options=json.loads(_OPTIONS)["options"])
    event.options[0].effects = {"relationships": {_MODEL: 1}}
    issues = OptionGenerator.validate_options_consistency(event, _STORY, ["赵甲"])
    assert any(_MODEL in issue for issue in issues)
    _private(logs)


@pytest.mark.parametrize("stream", [False, True])
def test_sdk_error_and_unrecognized_finish_reason_are_private(stream: bool, logs: Path) -> None:
    with _provider(400, (_STORY, "PrivateFinch317")) as ai:
        client = ai.ai_client
        with pytest.raises(openai.APIStatusError):
            if stream:
                list(client.stream(_PERSON, _USER))
            else:
                client.call(_PERSON, _USER)
        if stream:
            chunks = list(client.stream(_PERSON, _USER))
            assert chunks[-1].choices[0].finish_reason == "PrivateFinch317"
        else:
            with pytest.raises(ValueError, match="normal finish"):
                client.call(_PERSON, _USER)
    _private(logs)
    failure, invalid = _records(logs, "model.jsonl")
    assert failure["http_status"] == 400 and failure["outcome"] == "failure"
    assert invalid["finish_reason"] == "unknown" and invalid["streamed"] == stream


@pytest.mark.parametrize("refused", [False, True])
def test_daily_save_preserves_outcomes_and_safe_frames(
    refused: bool, logs: Path, db_engine: Any,
) -> None:
    with _provider(_STORY, _JUDGE, _OPTIONS) as ai, _saved(
        ai, daily=True, current=False
    ) as (loop, game_id, user):
        if refused:
            with db_engine.begin() as db:
                db.exec_driver_sql(
                    "CREATE TRIGGER refuse BEFORE INSERT ON game_states "
                    "WHEN json_extract(NEW.state_json, '$.current_event_data') IS NOT NULL "
                    "BEGIN SELECT RAISE(FAIL, 'PrivateFinch317'); END"
                )
        op = EventGenerationOperation(EventGenerationKey(game_id, 0, 1, "daily", "generate_missing"))
        _run_event_generation_operation(op, loop, game_id, GameLoopSession(loop, game_id, user))
        assert op.status == ("failed" if refused else "completed")
        saved = get_game_db().load_saved_game(game_id, user)
        assert saved and bool(saved.get("current_event_data")) != refused
    _private(logs)
    records = _records(logs)
    if refused:
        assert any(r.get("exception_frames") and r["exception_type"] for r in records)
    assert any(r.get("event") == "story_operation" and r.get("outcome") == op.status for r in records)
    assert any(r.get("event") == "story_candidate" for r in records)
    assert all("count" not in r for r in records if r.get("event") == "story_candidate")
    assert not any(r["message"].startswith(("story_candidate ", "story_finding ")) for r in records)


def test_weekly_custom_input_and_background_summaries_remain_private(logs: Path) -> None:
    bad = json.dumps({_MODEL: "PrivateFinch317"})
    with _provider(_EFFECTS, _STORY, _JUDGE, _SUMMARY, _SUMMARY, bad, bad) as ai, _saved(
        ai, daily=False, current=True,
    ) as (loop, _, _):
        result = loop.make_custom_choice(_USER)
        assert _STORY[:12] in result["story_continuation"]
        with ThreadPoolExecutor(max_workers=1) as worker:
            summary = worker.submit(ai.compress_story, _STORY, _USER, "zh").result(timeout=10)
            worker.submit(
                NarrativeManager.process_fact_updates, loop.player_state,
                [{"action": "new", "subject": _PERSON, "fact": _MODEL}],
            ).result(timeout=10)
        assert "summary" in summary and loop.player_state.established_facts[-1]["subject"] == _PERSON
    _private(logs)


def test_prefetch_database_failure_keeps_stack_without_sql_parameters(logs: Path, db_engine: Any) -> None:
    from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch

    set_feature("daily_recommended_prefetch", True)
    with _provider() as ai, _saved(ai, daily=True, current=True) as (loop, game_id, user):
        with db_engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TRIGGER refuse_insert BEFORE INSERT ON daily_recommended_prefetches "
                "BEGIN SELECT RAISE(FAIL, 'PrivateFinch317'); END"
            )
        with ThreadPoolExecutor(max_workers=1) as workers:
            result = workers.submit(
                ensure_daily_recommended_prefetch, game_id=game_id, user_id=user, game_loop=loop,
            ).result(timeout=10)
        assert result is None
    _private(logs)
    assert any(
        r["source_function"] == "ensure_daily_recommended_prefetch" and r.get("exception_frames")
        for r in _records(logs)
    )


def test_english_opening_and_choice_correction_keep_the_real_output(logs: Path) -> None:
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    prose = "Mara turned the key and found the PrivateFinch317 letter under her door."
    with _provider(prose, json.dumps({_MODEL: _USER}), _EFFECTS) as ai:
        chunks: list[str] = []
        creator = CharacterCreator(ai, language="en")
        opening = creator.generate_opening_story(
            {"era": {"year": 1421}}, "Mara", _USER, stream_callback=chunks.append,
        )
        assert opening == "".join(chunks) == prose
        service = StoryService(ai, language="en")
        assert service.generate_custom_choice_effects(prose, "Go to PrivateFinch317") == json.loads(_EFFECTS)
    _private(logs)


def test_unreviewed_log_extras_do_not_bypass_legacy_story_telemetry(logs: Path) -> None:
    from src.game.world_projection_schema import WorldProjectionExtractionError

    for module in ("src.ai.narrative.character_arc", "src.game.story_service"):
        try:
            raise WorldProjectionExtractionError(_USER, code="provider_error")
        except WorldProjectionExtractionError:
            logging.getLogger(module).exception(
                "Story helper failed", extra={"unexpected": {"value": _MODEL}, "draft": _STORY}
            )
    logging.getLogger("unrelated").info("ordinary", extra={"preserved": "ordinary"})
    _private(logs)
    records = _records(logs)
    failures = [r for r in records if r.get("exception_type") == "WorldProjectionExtractionError"]
    assert len(failures) == 2
    assert all(r.get("provider_code") == "provider_error" and r["exception_frames"] for r in failures)
    assert any(r.get("preserved") == "ordinary" and r["message"] == "ordinary" for r in records)


def _recognize(client: Any) -> dict[str, list[dict[str, Any]]]:
    from src.services.entity_recognition_service import EntityRecognitionService

    create: Callable[[Any], EntityRecognitionService] = EntityRecognitionService
    return create(client).recognize_from_history([{"event_description": _PERSON + _STORY}], [], [], [])


def test_history_authentication_failure_keeps_the_fallback_and_diagnostics(logs: Path) -> None:
    expected = _recognize(None)
    with _provider(401) as ai:
        result = _recognize(ai.ai_client)
    assert result == expected
    _private(logs)
    (model,) = _records(logs, "model.jsonl")
    assert model["outcome"] == "failure" and model["http_status"] == 401
    plain = (logs / "plain.log").read_text()
    assert "AuthenticationError" in plain and "Traceback (most recent call last)" not in plain
    assert any(
        r.get("exception_type") == "AuthenticationError" and r.get("exception_frames")
        and r["http_status"] == 401 for r in _records(logs)
    )


def test_history_missing_credentials_are_not_a_remote_authentication_failure(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import settings
    from src.ai.client import AIClient

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    assert _recognize(AIClient()) == _recognize(None)
    _private(logs)
    (failed,) = (r for r in _records(logs) if r.get("error_code") == "missing_api_key")
    assert failed["outcome"] == "failed" and "exception_frames" not in failed
    assert not any(r.get("http_status") or r["outcome"] == "success" for r in _records(logs, "model.jsonl"))


@contextmanager
def _pictures(
    monkeypatch: pytest.MonkeyPatch, *parts: Union[str, int, dict[str, Any]],
) -> Iterator[ImageClient]:
    from config.settings import settings
    from src.ai.image_prompt_builder import DeepSeekPromptEnhancer

    with _provider(*parts) as ai:
        base = str(ai.ai_client.require_openai_client().base_url)
        model = "deepseek-v4-flash"
        monkeypatch.setattr(settings, "SCENE_ANALYZER_API_KEY", _KEY)
        monkeypatch.setattr(settings, "SCENE_ANALYZER_BASE_URL", base)
        monkeypatch.setattr(settings, "SCENE_ANALYZER_MODEL", model)
        monkeypatch.delenv("MINIMAX_E2E_LOCAL_IMAGE", raising=False)
        client = ImageClient(api_key=_KEY, base_url=base, model="image-01")
        try:
            yield client
        finally:
            client.session.close()
            with DeepSeekPromptEnhancer._clients_lock:
                sdk = DeepSeekPromptEnhancer._clients.pop((_KEY, base, model), None)
            if sdk:
                sdk.require_openai_client().close()


def test_appearance_and_prompt_keep_real_output_and_token_usage(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _pictures(monkeypatch, _USER, json.dumps({"face_shape": _MODEL}), 401) as client:
        assert client.generate_image_prompt_with_deepseek({"name": _PERSON}) == _USER
        anchor = client.generate_appearance_anchor(_PERSON, _STORY)
        assert anchor["name"] == _PERSON and anchor["face_shape"] == _MODEL
        fallback = client.generate_appearance_anchor(_PERSON, _USER)
        assert fallback["is_fallback"] and fallback["facial_features"] == _USER
    _private(logs)
    first, second, last = _records(logs, "model.jsonl")
    assert first["total_tokens"] == second["total_tokens"] == 22
    assert last["outcome"] == "failure" and last["http_status"] == 401


def test_scene_moderation_rewrite_keeps_prompt_out_of_both_handlers(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.image.scene_service import SceneImageService
    from src.services.image_storage import ImageStorageService

    excerpt = _PERSON + "推开北门，手中握着青铜铭牌。"
    rejection = {"base_resp": {"status_code": 1026, "status_msg": f"{_USER} {_KEY}"}}
    with _pictures(
        monkeypatch, f"【场景描述】{excerpt}", rejection,
        f"【场景描述】{_USER}\n【提示词】{_MODEL}", {"data": {"image_base64": ["U3ludGhldGlj"]}},
    ) as client, SessionLocal() as db:
        storage = ImageStorageService("local", logs / _PERSON)
        rendered = SceneImageService(db, client, storage).render_round_scene(
            game_id=1, story_text=excerpt + _STORY, character_settings={"name": _PERSON},
            player_name=_PERSON, player_image_id=None, week=None, get_player_image_func=None, speculative=True,
        )
        assert rendered.description == _USER and _MODEL in rendered.prompt and rendered.data == b"Synthetic"
    _private(logs)
    assert [e["outcome"] for e in _records(logs, "model.jsonl")] == ["success", "failure", "success", "success"]


def test_portrait_and_opening_failure_keep_provider_code_without_feedback(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.ai.image_exceptions import ImageProviderError
    import asyncio

    from fastapi import HTTPException

    from config.settings import Settings
    from src.api.routers.images import generate_image
    from src.api.schemas import GenerateImageRequest

    error = {"base_resp": {"status_code": 2056, "status_msg": _USER}, "trace_id": "trace-safe-12"}
    # A generic response id can contain provider-authored text, not a trace.
    no_trace = {"base_resp": error["base_resp"], "id": _MODEL}
    with _pictures(monkeypatch, "{}", error, f"【场景描述】{_STORY[:22]}", no_trace) as client, SessionLocal() as db:
        monkeypatch.setattr(Settings, "IMAGE_API_KEY", _KEY)
        monkeypatch.setattr(Settings, "IMAGE_API_BASE_URL", client.base_url)
        monkeypatch.setattr(Settings, "IMAGE_LOCAL_PATH", logs / "portrait")
        monkeypatch.setattr(Settings, "IMAGE_STORAGE_TYPE", "local")
        owner: Any
        owner, game_id = _create_owned_fixture(language="zh")
        request = GenerateImageRequest.model_validate({
            "game_id": game_id, "image_type": "character", "entity_name": _PERSON,
            "description": _USER, "feedback": _MODEL,
        })
        with pytest.raises(HTTPException) as failure:
            asyncio.run(generate_image(request, db, owner))
        detail: Any = failure.value.detail
        assert failure.value.status_code == 503 and detail["code"] == "minimax_2056"
        with pytest.raises(ImageProviderError):
            client.generate_opening_illustration(_STORY, {"name": _PERSON})
    _private(logs)
    first, second = [r for r in _records(logs, "model.jsonl") if r["outcome"] == "failure"]
    assert first["provider_code"] == second["provider_code"] == "minimax_2056"
    assert first["provider_trace_id"] == "trace-safe-12"
    assert not second.get("provider_trace_id")
    assert any(
        r.get("provider_code") == "minimax_2056" and r.get("provider_category") == "capacity"
        and r.get("retryable") is False for r in _records(logs)
    )


def test_collected_entities_and_feedback_remain_usable_without_logging_names(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import Settings
    from src.services.collection_service import CollectionService
    from src.services.image.prompt_enhancer import PromptEnhancer

    monkeypatch.setattr(Settings, "IMAGE_LOCAL_PATH", logs / "collection")
    monkeypatch.setattr(Settings, "IMAGE_STORAGE_TYPE", "local")
    with SessionLocal() as db:
        added = CollectionService(db).add_entities(
            PlayerState(), [{"name": "青铜铭牌"}], [], [{"name": _PERSON}],
        )
        assert added["added_items"] == ["青铜铭牌"] and added["added_characters"] == [_PERSON]
    enhancer = PromptEnhancer()
    enhancer.record_feedback(1, _PERSON, _USER)
    assert enhancer.character_feedback[_PERSON][0].feedback_text == _USER
    _private(logs)


def test_round_entity_image_failure_keeps_name_and_traceback_private(
    logs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.game.round.illustration_service import RoundIllustrationService
    from src.services.image_storage import ImageStorageService
    from tests.story_commit_fixture import saved_event_origin

    _, game_id = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="于谦", age=25)
    state.current_event_data = GameEvent(
        event_description="于谦看见青铜铭牌。", event_id="source", revision=1,
        options=json.loads(_OPTIONS)["options"], story_date="",
    ).model_dump()
    assert get_game_db().save_game_progress(game_id, state)
    error = {"base_resp": {"status_code": 2056, "status_msg": _MODEL}}
    with _pictures(monkeypatch, error) as client, SessionLocal() as db:
        service = RoundIllustrationService(client, ImageStorageService("local", logs / "weekly"), db)
        origin = saved_event_origin(db, game_id)
        assert service._generate_entity_image(
            game_id, "青铜铭牌", "item", _USER, "明代", origin=origin
        ) is None
    _private(logs)
    (failure,) = _records(logs, "model.jsonl")
    assert failure["outcome"] == "failure" and failure["provider_code"] == "minimax_2056"
    assert any(
        r["source_function"] == "_generate_entity_image" and r.get("exception_frames")
        for r in _records(logs)
    )


def test_missing_image_cleanup_preserves_the_warning_without_its_path(logs: Path) -> None:
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=logs / "files")
    assert not storage.delete_image(f"{_PERSON}/{_USER}.png")
    _private(logs)
    assert "Image not found for deletion" in (logs / "plain.log").read_text()


def test_application_logger_preserves_context_and_ignores_forged_extras(logs: Path) -> None:
    from src.observability.request_context import RequestContext, request_context

    with request_context(RequestContext(request_id="req-2")):
        logging.getLogger("src.api.routers.images").error(
            _MODEL,
            extra={"request_id": _USER, "prompt": _STORY, "draft": _PERSON},
        )
    _private(logs)
    records = [r for r in _records(logs) if r.get("logger") == "src.api.routers.images"]
    assert len(records) == 1 and records[0]["request_id"] == "req-2"
    assert records[0]["message_suppressed"] is True
    assert not {"prompt", "draft"} & records[0].keys()


@pytest.mark.parametrize("path", ["save", "restore", "active", "scene"])
def test_session_failure_does_not_log_state_or_file_names(
    path: str, logs: Path, db_engine: Any,
) -> None:
    from fastapi import HTTPException

    from src.api.services.session_service import session_service
    from src.database.models import GameState, SceneImage
    from src.database.save_point_repository import SavePointRepository
    from src.services.image_storage import ImageStorageService

    user, game_id = _create_owned_fixture(language="zh")
    player = PlayerState(player_name=_PERSON, age=23, life_vision=_USER)
    if path == "save":
        with db_engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TRIGGER refuse_point BEFORE INSERT ON game_states "
                "WHEN NEW.is_save_point=1 BEGIN SELECT RAISE(ABORT, 'PrivateFinch317'); END"
            )
        assert SavePointRepository().create_save_point(game_id, user, player, _MODEL) is None
    elif path in {"restore", "active"}:
        with SessionLocal.begin() as db:
            db.add(GameState(game_id=game_id, age=23, week=0,
                             state_json={**player.to_dict(), "story_history": _MODEL}))
        import asyncio

        from fastapi import Request
        from src.api.routers.games import get_active_game

        assert get_game_db().set_active_game(user, game_id)
        with pytest.raises(HTTPException) as failure:
            if path == "restore":
                session_service._restore_from_database(game_id, user)
            else:
                asyncio.run(get_active_game(Request({"type": "http", "headers": []}), user))
        assert failure.value.status_code == 500
        assert _MODEL not in str(failure.value.detail)
    else:
        with SessionLocal.begin() as db:
            db.add(SceneImage(
                game_id=game_id, week=0, round_number=1, scene_description=_USER,
                final_prompt=_PERSON, storage_path=_MODEL + ".jpg", storage_type="local",
            ))
        with SessionLocal() as db:
            session_service._check_recent_scene_images(db, game_id, player, ImageStorageService())
            assert db.query(SceneImage).one().importance_score == "missing"

    _private(logs)
    plain = (logs / "plain.log").read_text()
    assert "Traceback (most recent call last)" not in plain
    assert "INSERT INTO game_states" not in plain
    if path != "scene":
        assert any(r.get("exception_type") and r.get("exception_frames") for r in _records(logs))


def test_chat_failure_keeps_upstream_feedback_out_of_the_response(logs: Path) -> None:
    import asyncio

    from fastapi import HTTPException

    from src.api.routers.story import story_assistant_chat
    from src.api.schemas import StoryChatRequest
    from src.api.session_store import session_store

    with _provider(400) as ai, _saved(ai, daily=True, current=True) as (loop, game_id, user):
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            with pytest.raises(HTTPException) as error:
                asyncio.run(story_assistant_chat(game_id, StoryChatRequest(message=_USER), user))
            assert error.value.status_code == 500
            assert all(value not in str(error.value.detail) for value in _PRIVATE)
        finally:
            session_store.remove(game_id, user)
    _private(logs)
