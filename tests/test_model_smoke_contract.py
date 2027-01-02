import json
import logging
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import model_smoke
from tests import test_provider_attempts

endpoint = test_provider_attempts.endpoint


@pytest.mark.parametrize("words", [(), ((70, 0), (450, 2))])
def test_tts_smoke_reports_only_word_count_and_allows_estimation(words):
    from dataclasses import replace

    from src.services.story_tts_provider import DeterministicTTSProvider

    class FixtureProvider(DeterministicTTSProvider):
        def is_valid_cached_asset(self, path):
            return path.endswith(".wav")

        def synthesize(self, *args, **kwargs):
            audio = super().synthesize(*args, **kwargs)
            cue = replace(audio.paragraph_cues[0], word_cues=words)
            return replace(audio, paragraph_cues=(cue,))

    report = model_smoke._run_tts_check(FixtureProvider())
    assert report["playable"] and report["word_cue_count"] == len(words)
    assert "word_cues" not in report


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("body, expected", [
    ({"error": {"message": "untrusted (2056)"}}, None),
    ({"error": {"message": "busy (1002)"}}, "minimax_1002"),
    ({"error": {"code": "2061", "message": "untrusted (2056)"}}, "minimax_2061"),
    ({"error": {"code": 2056, "message": "untrusted (2061)"}}, "minimax_2056"),
    ({"error": {"code": "2056"}}, "minimax_2056"),
    ({"base_resp": {"status_code": 2056}}, "minimax_2056"),
    ({"base_resp": {"status_code": 2056.5}}, None),
    ({"base_resp": {"status_code": 2068}, "error": {"message": "untrusted (2056)"}}, "minimax_2068"),
])
def test_capacity_requires_a_structured_image_code(status, body, expected, monkeypatch):
    from src.ai.image_exceptions import ImageProviderError
    from src.ai.image_generator import ImageGenerator
    from tests.test_minimax_image_generation_contract import MiniMaxCaptureServer, _MiniMaxCaptureHandler

    monkeypatch.setenv("MINIMAX_E2E_LOCAL_IMAGE", "0")
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "127.0.0.1")
    with MiniMaxCaptureServer(body) as http:
        _MiniMaxCaptureHandler.response_status = status
        image = ImageGenerator(api_key="local-image", model="MiniMax-H3-Image", base_url=http.base_url)
        try:
            with pytest.raises(ImageProviderError) as caught:
                image._call_api("合成场景")
        finally:
            image.session.close()
        assert len(http.requests_seen) == 1
    if expected:
        assert caught.value.code == expected
    else:
        assert caught.value.code != "minimax_2056"
    safe = model_smoke._safe_error(caught.value)
    assert (safe["error_kind"] == "provider_capacity") == (expected == "minimax_2056")
    assert "untrusted" not in json.dumps(safe)


def test_invalid_voice_status_is_not_truncated_to_a_capacity_error():
    from src.services.minimax_story_tts_provider import MiniMaxBusinessError, _raise_for_base_resp

    with pytest.raises(MiniMaxBusinessError) as caught:
        _raise_for_base_resp({"base_resp": {"status_code": 2056.9}})
    assert model_smoke._safe_error(caught.value)["error_kind"] != "provider_capacity"


@pytest.mark.parametrize("voice_code", [2056, 2061])
def test_minimax_capacity_is_terminal_and_scoped_to_one_smoke_job(
    voice_code, tmp_path, story_edit_db, monkeypatch
):
    from src.ai.image_generator import ImageGenerator
    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxBusinessError, MiniMaxTTSProvider
    from src.services.story_tts_provider import TTSProviderUnavailableError
    from tests.test_minimax_image_generation_contract import MiniMaxCaptureServer
    from tests.test_minimax_tts_receive_deadlines import provider_server

    for name in ("MINIMAX_E2E_LOCAL_AUDIO", "MINIMAX_E2E_LOCAL_IMAGE"):
        monkeypatch.setenv(name, "0")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    secret = "private-2056 sk-fake-marker https://private.invalid/secret"
    starts = []

    def reject(socket):
        socket.send(json.dumps({"event": "connected_success"}))
        starts.append(json.loads(socket.recv(timeout=3))["event"])
        socket.send(json.dumps({"base_resp": {"status_code": voice_code, "status_msg": secret}}))

    checks = []
    with MiniMaxCaptureServer({"error": {"code": 2056, "message": secret}}) as http, provider_server(reject) as ws:
        image = ImageGenerator(api_key="local-image", model="MiniMax-H3-Image", base_url=http.base_url)
        voice = MiniMaxTTSProvider(config=MiniMaxConfig.from_env(
            env={"MINIMAX_API_KEY": "local-voice", "MINIMAX_TTS_WEBSOCKET_URL": ws,
                 "MINIMAX_TIMEOUT_SECONDS": "3"}, voice_asset_dir=tmp_path,
        ))
        # Check the actual wrapper chain before the durable job hides it.
        with pytest.raises(TTSProviderUnavailableError) as caught:
            voice.synthesize_scene({"text": "合成场景", "text_hash": "synthetic"}, "warm_female", 1.0)
        assert isinstance(caught.value.__cause__, MiniMaxBusinessError)
        logger = logging.getLogger("model")
        previous = logger.level
        collector = model_smoke.ModelEventCollector()
        logger.addHandler(collector)
        logger.setLevel(logging.INFO)
        try:
            model_smoke._check(
                checks, "image_generation_persistence_and_resource", "minimax", image.model,
                lambda: model_smoke._run_image_check(image, tmp_path, None),
            )
            model_smoke._check(
                checks, "tts_generation_persistence_and_playability", "minimax", voice.model,
                lambda: model_smoke._run_tts_check(voice, None, collector),
            )
        finally:
            image.session.close()
            logger.removeHandler(collector)
            logger.setLevel(previous)
            collector.close()
        assert [r["path"] for r in http.requests_seen] == ["/v1/images/generations"]
        assert starts == ["task_start", "task_start"]

    report = model_smoke._build_report(checks, collector.events, "2026-12-01T00:00:00Z")
    expected = ["provider_capacity", "provider_capacity" if voice_code == 2056 else "unknown"]
    assert [e["provider_code"] for e in collector.events] == ["minimax_2056", str(voice_code)]
    assert [e["error_kind"] for e in collector.events] == expected
    assert [c["error_kind"] for c in report["checks"]] == expected
    assert model_smoke._safe_error(caught.value)["error_kind"] == expected[1]
    assert model_smoke._safe_error(RuntimeError(secret))["error_kind"] == "unknown"
    assert model_smoke._safe_error(MiniMaxBusinessError(1002))["error_kind"] == "rate_limit"
    assert report["status"] == "failed" and not report["warnings"]
    assert "provider_capacity_exhausted" in report["errors"]
    assert "one_or_more_smoke_checks_failed" in report["errors"]
    assert report["model_events"]["unknown_error_count"] == int(voice_code != 2056)
    for check in report["checks"]:
        assert check["outcome"] == "failed"
        if check["error_kind"] == "provider_capacity":
            assert check["provider_code"] == "2056" and check["retryable"] is False
    for marker in secret.split() + ["local-image", "local-voice", "127.0.0.1", "观星台"]:
        assert marker not in json.dumps([report, collector.events], ensure_ascii=False)
    assert all(key not in json.dumps(report) for key in ("user_id", "game_id", "job_id"))


def test_smoke_capacity_cannot_be_cleared_by_an_unrelated_success():
    report = model_smoke._build_report(
        [{"name": "other", "outcome": "passed"}],
        [{"outcome": "failure", "phase": "provider", "error_kind": "provider_capacity"}],
        "2026-12-01T00:00:00Z",
    )
    assert report["status"] == "failed"
    assert report["errors"] == ["provider_capacity_exhausted"]
    assert not report["warnings"]


def test_model_smoke_requires_explicit_real_provider_mode(monkeypatch):
    monkeypatch.delenv("MODEL_SMOKE_ENABLED", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-openai")
    monkeypatch.setenv("MINIMAX_API_KEY", "sk-live-minimax")

    with pytest.raises(RuntimeError, match="MODEL_SMOKE_ENABLED"):
        model_smoke._require_real_credentials()

    monkeypatch.setenv("MODEL_SMOKE_ENABLED", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key-for-testing")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        model_smoke._require_real_credentials()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-openai")
    monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "1")
    with pytest.raises(RuntimeError, match="E2E_DETERMINISTIC_STORY"):
        model_smoke._require_real_credentials()


def test_model_smoke_report_schema_is_payload_free():
    checks = [
        {
            "name": "text_generation_and_constraints",
            "provider": "openai-compatible",
            "model": "test-model",
            "outcome": "passed",
            "duration_ms": 12.5,
        }
    ]
    events = [
        {
            "outcome": "success",
            "fallback_from": None,
            "error_kind": None,
            "phase": "provider",
        },
        {
            "outcome": "failure",
            "fallback_from": None,
            "error_kind": "rate_limit",
            "phase": "provider",
        },
    ]

    report = model_smoke._build_report(checks, events, "2026-09-06T00:00:00Z")

    assert report["schema_version"] == 1
    assert report["status"] == "passed"
    assert report["fixture"] == model_smoke.FIXTURE_PREFIX
    assert set(report) == {
        "schema_version",
        "status",
        "started_at",
        "finished_at",
        "fixture",
        "checks",
        "warnings",
        "errors",
        "model_events",
    }
    assert report["warnings"] == ["provider_retry_observed"]
    assert report["model_events"] == {
        "count": 2,
        "success_count": 1,
        "failure_count": 1,
        "fallback_count": 0,
        "unknown_error_count": 0,
    }
    serialized = json.dumps(report)
    assert "prompt" not in serialized
    assert "response" not in serialized
    assert "story text" not in serialized


def test_story_origin_smoke_checks_real_origin_validation_with_one_call():
    from src.observability.request_context import current_request_context

    collector = SimpleNamespace(events=[])

    class Provider:
        def generate_completion_json(self, **_kwargs):
            context = current_request_context()
            collector.events.append({
                "operation_id": context.operation_id,
                "phase": "provider",
                "outcome": "success",
                "finish_reason": "stop",
            })
            return {
                "start_date": "2026-08-13",
                "starting_age": 28,
                "era_description": "2020年代的上海",
                "life_stage_description": "28岁的职业阶段",
                "world_context": "上海的现代设计行业",
            }

    assert model_smoke._run_story_origin_check(Provider(), collector) == {
        "provider_calls": 1,
        "constraints_matched": True,
    }


def test_story_origin_smoke_rejects_hidden_second_provider_call():
    from src.observability.request_context import current_request_context

    collector = SimpleNamespace(events=[])

    class Provider:
        calls = 0

        def generate_completion_json(self, **_kwargs):
            self.calls += 1
            context = current_request_context()
            collector.events.append({
                "operation_id": context.operation_id,
                "phase": "provider",
                "outcome": "success",
                "finish_reason": "stop",
            })
            return {
                "start_date": "2026-08-13",
                "starting_age": 27 if self.calls == 1 else 28,
                "era_description": "2020年代的上海",
                "life_stage_description": "设计师的职业阶段",
                "world_context": "上海的现代设计行业",
            }

    provider = Provider()
    with pytest.raises(RuntimeError, match="story_origin_repeated_provider_call"):
        model_smoke._run_story_origin_check(provider, collector)
    assert provider.calls == 2


def test_story_origin_smoke_rejects_hidden_transport_retry():
    from src.observability.request_context import current_request_context

    collector = SimpleNamespace(events=[])

    class Provider:
        def generate_completion_json(self, **_kwargs):
            context = current_request_context()
            for _ in range(2):
                collector.events.append({
                    "operation_id": context.operation_id,
                    "phase": "provider",
                    "outcome": "success",
                    "finish_reason": "stop",
                })
            return {
                "start_date": "2026-08-13",
                "starting_age": 28,
                "era_description": "2020年代的上海",
                "life_stage_description": "设计师的职业阶段",
                "world_context": "上海的现代设计行业",
            }

    with pytest.raises(RuntimeError, match="story_origin_provider_attempts_invalid"):
        model_smoke._run_story_origin_check(Provider(), collector)


def test_story_origin_smoke_rejects_provider_token_limit():
    from src.observability.request_context import current_request_context

    collector = SimpleNamespace(events=[])

    class Provider:
        def generate_completion_json(self, **_kwargs):
            context = current_request_context()
            collector.events.append({
                "operation_id": context.operation_id,
                "phase": "provider",
                "outcome": "success",
                "finish_reason": "length",
            })
            return {
                "start_date": "2026-08-13",
                "starting_age": 28,
                "era_description": "2020年代的上海",
                "life_stage_description": "设计师的职业阶段",
                "world_context": "上海的现代设计行业",
            }

    with pytest.raises(RuntimeError, match="story_origin_provider_truncated"):
        model_smoke._run_story_origin_check(Provider(), collector)


def test_model_smoke_run_includes_story_origin_in_release_report(monkeypatch, tmp_path):
    from src.ai import generator as generator_module
    from src.ai import image_generator as image_module
    from src.services import minimax_story_tts_provider as tts_module

    fake_text_generator = SimpleNamespace(ai_client=SimpleNamespace(model="test-text"))
    monkeypatch.setattr(generator_module, "EventGenerator", lambda **_kwargs: fake_text_generator)
    monkeypatch.setattr(image_module, "ImageGenerator", lambda: SimpleNamespace(model="test-image"))
    monkeypatch.setattr(tts_module, "MiniMaxTTSProvider", lambda: SimpleNamespace(model="test-tts"))
    monkeypatch.setattr(model_smoke, "_require_real_credentials", lambda: None)
    monkeypatch.setattr(model_smoke, "_check_audio_runtime", lambda: None)
    monkeypatch.setattr(
        model_smoke, "_configure_safe_logging", lambda _path: SimpleNamespace(events=[])
    )
    for name in ("_run_text_checks", "_run_image_check", "_run_tts_check", "_run_projection_check", "_run_daily_opening_check", "_run_story_import_check"):
        details = {"delivery_mode": "model", "option_source": "model", "persisted": True} if name == "_run_daily_opening_check" else {}
        monkeypatch.setattr(model_smoke, name, lambda *_args, result=details: result)
    origin_checks = []

    def origin_check(generator, _collector):
        origin_checks.append(generator)
        return {"provider_calls": 1, "constraints_matched": True}

    monkeypatch.setattr(model_smoke, "_run_story_origin_check", origin_check)
    report_path = tmp_path / "smoke-summary.json"
    assert model_smoke.run(report_path, tmp_path / "artifacts", None) == 0

    report = json.loads(report_path.read_text(encoding="utf-8"))
    origin = next(
        check for check in report["checks"] if check["name"] == "story_origin_generation"
    )
    assert origin["outcome"] == "passed"
    assert origin["details"] == {"provider_calls": 1, "constraints_matched": True}
    assert origin_checks == [fake_text_generator]
    assert any(check["name"] == "daily_opening_delivery" and check["outcome"] == "passed" for check in report["checks"])
    assert any(check["name"] == "story_import_continuation" and check["outcome"] == "passed" for check in report["checks"])


def test_model_smoke_writes_provider_events_as_jsonl(tmp_path):
    event_path = tmp_path / "model-events.jsonl"
    collector = model_smoke.ModelEventCollector(event_path)
    record = logging.LogRecord("model", logging.INFO, __file__, 1, "model_call", (), None)
    record.model_event = {
        "event": "model_call",
        "request_id": "release-smoke-request",
        "outcome": "success",
    }

    collector.emit(record)
    collector.close()

    lines = event_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == record.model_event


def test_model_smoke_blocks_fallback_even_when_provider_recovers():
    report = model_smoke._build_report(
        [
            {
                "name": "text_generation_and_constraints",
                "provider": "openai-compatible",
                "model": "fallback-model",
                "outcome": "passed",
            }
        ],
        [
            {
                "outcome": "failure",
                "fallback_from": None,
                "error_kind": "provider_5xx",
                "phase": "provider",
            },
            {
                "outcome": "success",
                "fallback_from": "primary-model",
                "error_kind": None,
                "phase": "provider",
            },
        ],
        "2026-09-06T00:00:00Z",
    )

    assert report["status"] == "failed"
    assert report["errors"] == ["fallback_requires_manual_confirmation"]


def test_deployment_requires_model_smoke_and_workflow_is_protected():
    root = Path(__file__).resolve().parents[1]
    deploy = (root / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/model-smoke.yml").read_text(encoding="utf-8")
    test_script = (root / "test.sh").read_text(encoding="utf-8")

    assert "const requiredWorkflows = [" in deploy
    assert "'Model Smoke'" in deploy
    assert "workflow_id: 'model-smoke.yml'" in deploy
    assert "environment:\n      name: model-smoke" in workflow
    assert "MODEL_SMOKE_ENABLED: \"1\"" in workflow
    assert "E2E_DETERMINISTIC_STORY: \"0\"" in workflow
    assert "model-smoke)" in test_script


def test_successful_dispatched_model_smoke_explicitly_starts_candidate_deploy():
    root = Path(__file__).resolve().parents[1]
    deploy = (root / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/model-smoke.yml").read_text(encoding="utf-8")

    assert "request-deploy:" in workflow
    assert "needs: model-smoke" in workflow
    assert "github.event_name == 'workflow_dispatch' && inputs.deploy_after_success" in workflow
    assert "deploy_after_success: 'true'" in deploy
    assert "actions: write" in workflow
    assert "workflow_id: 'deploy-production.yml'" in workflow
    assert "candidate_sha: process.env.CANDIDATE_SHA" in workflow
    assert "candidate_sha:" in deploy
    assert "${{ inputs.candidate_sha }}" in deploy


def test_daily_release_smoke_uses_production_flags_without_credential_traces():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    workflow = (root / '.github/workflows/model-smoke.yml').read_text()
    runner = (root / 'test.sh').read_text()
    browser = (root / 'frontend/e2e/model-smoke.spec.ts').read_text()
    assert 'ENABLE_CONSTRAINT_HARNESS: "true"' in workflow
    assert 'ENABLE_SOFT_NARRATIVE_LENGTHS: "true"' in workflow
    assert 'ENABLE_UNIFIED_NARRATIVE_BUDGETS: "false"' in workflow
    assert 'e2e/model-smoke.spec.ts --project=core --workers=1 --trace=off' in runner
    assert 'trace.zip' not in workflow
    assert 'await expect(expand).toBeVisible()' in browser


def test_safe_opening_is_playable_but_does_not_pass_model_quality_release_gate():
    report = model_smoke._build_report([
        {"name": "daily_opening_delivery", "outcome": "passed", "details": {
            "delivery_mode": "safe_first_day", "persisted": True, "options": 3,
        }},
    ], [], "2026-09-27T00:00:00Z")
    assert report["status"] == "failed"
    assert "daily_opening_used_safe_fallback" in report["errors"]
    replay = model_smoke._build_report(report["checks"], [], model_smoke._utc_now())
    assert replay["errors"] == report["errors"] and replay["checks"] == report["checks"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "case, expected_calls, source",
    [
        ("safe", 2, "includes_local"),
        ("model", 3, "model"),
        ("overflow", 5, "model"),
        ("supplement", 4, "model"),
        ("command", 4, "invalid"),
        ("partial", 4, "includes_local"),
        ("none", 4, "includes_local"),
        ("empty", 3, "includes_local"),
    ],
)
def test_daily_smoke_reports_source_in_check_and_summary(
    endpoint, tmp_path, monkeypatch, capsys, case, expected_calls, source,
):
    from src.ai.generator import EventGenerator
    from tests.test_narrative_envelopes import OPTIONS, REVIEW
    from tests.test_provider_attempts import Reply

    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    generator = EventGenerator(api_key="test-only", model=endpoint.client.model, use_cache=False)
    generator.ai_client.client = endpoint.client.require_openai_client()
    fallback = case == "safe"
    item = "智能手机" if fallback else "一本旧书"
    prose = (f"于谦仔细端详了手里的物件，却不愿立刻放下。他拿起{item}。\n\n"
             "清晨书房里，木桌旁的旧图还摊开着，窗外有人轻轻敲门。\n\n"
             "他把舆图藏好，站起身来。他得决定先去应门，还是先核实手边的记载。")
    drafts = [prose]
    if case == "overflow":
        drafts = [prose + "他重新展开旧图。" * 320, prose + "他在窗边等候。" * 310, prose]
    endpoint.replies.extend(Reply(text=text) for text in drafts)
    if fallback:
        endpoint.replies.append(Reply(500, "synthetic", retry_ms=1))
    else:
        choices = json.loads(OPTIONS)["options"]
        pair = json.dumps({"options": choices[:2]})
        last = json.dumps({"options": choices[2:]})
        missing = json.dumps({"options": []})
        responses = {
            "model": [OPTIONS],
            "overflow": [OPTIONS],
            "supplement": [pair, last],
            "command": [pair, json.dumps({"options": [{**choices[2], "text": "点击存档按钮"}]})],
            "partial": [pair, pair],
            "none": [missing, missing],
            "empty": [""],
        }
        endpoint.replies.extend(Reply(text=raw) for raw in [REVIEW, *responses[case]])
    checks = []
    # This fixed conversation starts with prose. Do not let a random
    # introduction opportunity consume one of its HTTP responses.
    previous = random.getstate()
    try:
        random.seed(0)
        model_smoke._check(
            checks, "daily_opening_delivery", "openai-compatible", generator.ai_client.model,
            lambda: model_smoke._run_daily_opening_check(generator, tmp_path, None),
        )
    finally:
        random.setstate(previous)
    assert endpoint.events[0]["budget_category"] == "prose"
    report = model_smoke._build_report(checks, endpoint.events, model_smoke._utc_now())
    emitted = [json.loads(line)["smoke_check"] for line in capsys.readouterr().out.splitlines()
               if line.startswith('{"smoke_check":')]
    assert len(endpoint.requests) == expected_calls
    assert len(checks) == 1 and emitted == checks == report["checks"]
    result = checks[0]
    if case == "command":
        assert result["outcome"] == report["status"] == "failed"
        assert result["error_message"] == "InterfaceOptionError"
        assert "点击存档按钮" not in json.dumps(report, ensure_ascii=False)
        assert not (tmp_path / "smoke-browser-session.json").exists()
        return
    from src.ai.budgets import measure_narrative_length

    expected = [
        {"attempt": i, "kind": kind, "units": measure_narrative_length(text, "zh")}
        for i, (text, kind) in enumerate(zip(drafts, ("initial", "repair", "rewrite")), 1)
    ]
    assert result["details"]["drafts"] == expected
    if not fallback:
        assert expected[-1]["units"] == result["details"]["story_units"]
    if case == "overflow":
        assert all(r["units"] > result["details"]["story_limit"] for r in expected[:-1])
    assert result["details"]["persisted"] and result["details"]["options"] == 3
    assert result["details"]["delivery_mode"] == ("safe_first_day" if fallback else "model")
    assert report["model_events"]["fallback_count"] == 0
    assert result["outcome"] == report["status"] == ("passed" if source == "model" else "failed")
    assert result["details"]["option_source"] == source
    if source == "includes_local":
        reason = "daily_opening_used_safe_fallback" if fallback else "daily_opening_used_local_options"
        assert result["error_kind"] == reason
        assert reason in report["errors"]
    replay = model_smoke._build_report(report["checks"], endpoint.events, model_smoke._utc_now())
    assert replay["checks"] == report["checks"] and replay["errors"] == report["errors"]
    assert prose not in json.dumps(report, ensure_ascii=False)


@pytest.mark.parametrize("mode", ["safe_first_day", "other", None])
def test_daily_smoke_normalizes_inconsistent_saved_check_without_losing_evidence(mode):
    details = {"persisted": True, "options": 3}
    if mode is not None:
        details["delivery_mode"] = mode
    original = {"name": "daily_opening_delivery", "outcome": "passed", "details": details}
    report = model_smoke._build_report([original], [], model_smoke._utc_now())
    reason = "daily_opening_used_safe_fallback" if mode == "safe_first_day" else "daily_opening_source_unknown"
    assert report["checks"][0]["outcome"] == report["status"] == "failed"
    assert report["checks"][0]["details"] == details and original["outcome"] == "passed"
    assert reason in report["errors"] and report["checks"][0]["error_kind"] == reason


@pytest.mark.parametrize("source", ["includes_local", "unknown", None, False])
def test_daily_smoke_requires_explicit_model_option_source(source):
    details = {"delivery_mode": "model", "persisted": True, "options": 3}
    if source is not None:
        details["option_source"] = source
    check = {"name": "daily_opening_delivery", "outcome": "passed", "details": details}
    report = model_smoke._build_report([check], [], model_smoke._utc_now())
    assert report["status"] == report["checks"][0]["outcome"] == "failed"
    expected = ("daily_opening_used_local_options" if source == "includes_local"
                else "daily_opening_option_source_unknown")
    assert report["checks"][0]["error_kind"] == expected and expected in report["errors"]
    assert check["outcome"] == "passed"


@pytest.mark.parametrize("persisted", [False, 1, "true", None])
def test_daily_smoke_requires_confirmed_readback_on_replay(persisted):
    details = {"delivery_mode": "model", "option_source": "model"}
    if persisted is not None:
        details["persisted"] = persisted
    check = {"name": "daily_opening_delivery", "outcome": "passed", "details": details}
    report = model_smoke._build_report([check], [], model_smoke._utc_now())
    assert report["status"] == report["checks"][0]["outcome"] == "failed"
    assert "daily_opening_persistence_unconfirmed" in report["errors"]
    assert check["outcome"] == "passed"


def test_daily_smoke_preserves_provider_failure_without_delivery():
    original = {"name": "daily_opening_delivery", "outcome": "failed", "error_kind": "provider_5xx"}
    report = model_smoke._build_report([original], [], model_smoke._utc_now())
    assert report["checks"] == [original]
    assert report["errors"] == ["one_or_more_smoke_checks_failed"]


@pytest.fixture
def projection_smoke(tmp_path, monkeypatch):
    """Drive the production SDK over loopback and inspect a file-backed database."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from sqlalchemy import create_engine

    from src.ai.generator import EventGenerator
    from src.database.models import Base, SessionLocal

    engine = create_engine(f"sqlite:///{tmp_path / 'projection-smoke.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setitem(SessionLocal.kw, "bind", engine)
    monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "0")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    payload = {
        "story_patch": {},
        "option_patches": {
            "0": {"fact_updates": ["The map was recorded."]},
            "1": {"fact_updates": ["The traveler left."]},
        },
    }
    requests = []
    response = {"finish_reason": "stop", "status": 200}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(self.path)
            body = json.dumps(
                {
                    "id": "projection",
                    "model": request["model"],
                    "created": 1,
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": response["finish_reason"],
                            "message": {"role": "assistant", "content": json.dumps(payload)},
                        }
                    ],
                }
            ).encode()
            self.send_response(response["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    generator = EventGenerator(api_key="loopback-only", model="deepseek-v4-flash", use_cache=False)
    client = generator.ai_client.require_openai_client()
    collector = model_smoke.ModelEventCollector()
    logger = logging.getLogger("model")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(collector)
    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        client.base_url = f"http://127.0.0.1:{server.server_port}/v1"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield generator, engine, requests, payload, response, collector
        finally:
            server.shutdown()
            thread.join(timeout=5)
            client.close()
            logger.removeHandler(collector)
            logger.setLevel(old_level)
            collector.close()
            engine.dispose()


@pytest.mark.parametrize("no_change", [False, True])
def test_projection_smoke_reads_back_the_settled_choice_and_its_world(
    projection_smoke, no_change, caplog
):
    from src.database.models import (
        DailyWorldProjection,
        DailyWorldProjectionAttempt,
        GameState,
        SessionLocal,
    )
    from src.game.state import PlayerState

    generator, _, requests, payload, _, collector = projection_smoke
    if no_change:
        payload["option_patches"] = {"0": {}, "1": {}}
    details = model_smoke._run_projection_check(generator, collector)
    assert requests == ["/v1/chat/completions"]
    assert not [record for record in caplog.records if record.exc_info]
    assert details["projection_status"] == "applied"
    assert details["provider_calls"] == 1
    assert details["state_reloaded"] is True
    assert details["attempt_outcome"] == "success"
    assert "traveler" not in json.dumps(details).lower()
    with SessionLocal() as db:
        projection = db.query(DailyWorldProjection).one()
        assert projection.applied_at and projection.status == "applied"
        assert db.query(DailyWorldProjectionAttempt).one().projection_id == projection.projection_id
        snapshots = db.query(GameState).order_by(GameState.state_id).all()
        assert snapshots[0].state_json["current_event_data"]["event_id"] == projection.event_id
        assert snapshots[-2].state_json["day_history"][0]["world_projection_status"] == "pending"
        player = PlayerState.from_dict(snapshots[-1].state_json)
        assert player.timeline["day_index"] == 1
        assert player.timeline["start_date"] == player.day_history[0]["story_date"]
        assert player.day_history[0]["world_projection_status"] == "applied"
        assert player.day_history[0]["choice_option_index"] == 0
        layer = player.world_projection_state
        assert layer["applied_through_day_index"] == 0
        assert layer["applied_sources"] == [
            {
                "event_id": projection.event_id,
                "revision": 1,
                "day_index": 0,
                "source_hash": projection.source_hash,
                "option_index": 0,
            }
        ]
        facts = [record["fact"] for record in layer["world"]["fact_updates"]]
        assert facts == ([] if no_change else ["The map was recorded."])


@pytest.mark.parametrize(
    "fault", ["blocked", "lost_ledger", "wrong_option", "wrong_story", "lost_world"]
)
def test_projection_smoke_fails_the_gate_if_application_did_not_survive_a_reload(
    projection_smoke, fault
):
    from src.database.models import DailyWorldProjection, DailyWorldProjectionAttempt, SessionLocal

    generator, engine, requests, _, _, collector = projection_smoke
    action = {
        "blocked": "SELECT RAISE(ABORT, 'application blocked');",
        "lost_ledger": """UPDATE game_states SET state_json = json_set(
            state_json, '$.world_projection_state.applied_sources', json('[]')
        ) WHERE state_id = NEW.state_id;""",
        "lost_world": """UPDATE game_states SET state_json = json_set(
            state_json, '$.world_projection_state.world.fact_updates', json('[]')
        ) WHERE state_id = NEW.state_id;""",
        "wrong_story": """UPDATE game_states SET state_json = json_set(
            state_json, '$.day_history[0].event_description', 'A different story.'
        ) WHERE state_id = NEW.state_id;""",
        "wrong_option": """UPDATE game_states SET state_json = json_set(
            state_json, '$.day_history[0].choice_option_index', 1
        ) WHERE state_id = NEW.state_id;""",
    }[fault]
    with engine.begin() as db:
        db.exec_driver_sql(f"""
            CREATE TRIGGER fault_on_applied_state AFTER INSERT ON game_states
            WHEN json_extract(NEW.state_json, '$.world_projection_state.applied_through_day_index') = 0
            BEGIN {action} END
        """)
    checks = []
    model_smoke._check(
        checks,
        "daily_world_projection_persistence",
        "openai-compatible",
        generator.ai_client.model,
        lambda: model_smoke._run_projection_check(generator, collector),
    )
    assert requests == ["/v1/chat/completions"]
    with SessionLocal() as db:
        assert db.query(DailyWorldProjectionAttempt).one().outcome == "success"
        assert db.query(DailyWorldProjection).one().status == (
            "ready" if fault == "blocked" else "applied"
        )
    assert checks[0]["outcome"] == "failed"
    assert model_smoke._build_report(checks, [], "2026-09-06T00:00:00Z")["status"] == "failed"


@pytest.mark.parametrize("failure", ["http", "truncated"])
def test_projection_smoke_rejects_incomplete_provider_calls_without_transport_retries(
    projection_smoke, failure
):
    generator, _, requests, _, response, collector = projection_smoke
    if failure == "http":
        response["status"] = 503
    else:
        response["finish_reason"] = "length"
    checks = []
    model_smoke._check(
        checks,
        "daily_world_projection_persistence",
        "openai-compatible",
        generator.ai_client.model,
        lambda: model_smoke._run_projection_check(generator, collector),
    )
    assert requests == ["/v1/chat/completions"]
    assert checks[0]["outcome"] == "failed"


@pytest.mark.parametrize("real_smoke", [False, True], ids=["browser", "release"])
def test_browser_and_model_smoke_resolve_separate_text_credentials(real_smoke):
    """Evaluate the runner's assignments in a fresh process with inherited SDK credentials."""
    import os
    import re
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (root / "test.sh").read_text(encoding="utf-8")
    section = "run_model_smoke_impl" if real_smoke else "run_e2e_browser_impl"
    runner = script.split(f"{section}() {{", 1)[1].split("\n}", 1)[0]
    launch = re.search(r"((?:^ +\w+=.*\\\n)+) +python run_api\.py ", runner, re.MULTILINE)
    assert launch
    # Configuration is imported after the shell applies assignments, just like run_api.py.
    probe = """
import os
from config.settings import settings
from src.ai.image_config import get_scene_analyzer_config

release = os.environ["E2E_DETERMINISTIC_STORY"] == "0"
assert release == (os.environ["EXPECT_REAL"] == "1")
assert settings.OPENAI_API_KEY == ("inherited-text" if release else "")
assert get_scene_analyzer_config()[0] == ("inherited-analyzer" if release else "")
assert settings.get_image_api_key() == "inherited-image"
"""
    subprocess.run(
        ["bash", "-c", launch[1] + ' "$1" -c "$2"', "runner", sys.executable, probe],
        cwd=root,
        env={
            **os.environ,
            "EXPECT_REAL": "1" if real_smoke else "0",
            "OPENAI_API_KEY": "inherited-text",
            "SCENE_ANALYZER_API_KEY": "inherited-analyzer",
            "IMAGE_API_KEY": "inherited-image",
        },
        check=True,
    )


def test_projection_reply_cannot_attach_to_a_new_game_after_deletion(projection_smoke):
    """Delete the save on the wire, before the production SDK consumes the reply."""
    from uuid import uuid4

    from src.database.game_repository import GameRepository
    from src.database.models import (
        DailyWorldProjection,
        DailyWorldProjectionAttempt,
        Game,
        GameState,
        SessionLocal,
        User,
    )

    generator, _, requests, _, _, collector = projection_smoke
    crossed = {}

    def replace_game(response):
        response.raise_for_status()
        games = GameRepository()
        with SessionLocal.begin() as db:
            old = db.query(Game).one()
            fresh = User(private_id=uuid4().hex, public_id=uuid4().hex[:8])
            db.add(fresh)
            db.flush()
            owner, old_id, next_owner = old.user_id, old.game_id, fresh.user_id
        assert games.delete_saved_game(old_id, owner)
        crossed["old"] = old_id
        crossed["new"] = games.create_game(
            user_id=next_owner, initial_state={"player_name": "new traveler"}
        )

    hooks = generator.ai_client.require_openai_client()._client.event_hooks["response"]
    hooks.append(replace_game)
    try:
        with pytest.raises(RuntimeError, match="daily_projection_attempt_failed"):
            model_smoke._run_projection_check(generator, collector)
    finally:
        hooks.remove(replace_game)

    assert requests == ["/v1/chat/completions"]
    assert crossed["old"] != crossed["new"]
    with SessionLocal() as db:
        task = db.query(DailyWorldProjection).one()
        attempt = db.query(DailyWorldProjectionAttempt).one()
        assert task.status == "superseded" and task.story_patch_json is None
        assert attempt.outcome == "lease_lost"
        assert db.get(Game, crossed["old"]) is None
        assert db.get(Game, crossed["new"]).initial_state == {"player_name": "new traveler"}
        assert not db.query(GameState).filter_by(game_id=crossed["new"]).count()


@pytest.mark.integration
@pytest.mark.parametrize(
    "case, limit",
    [("single", 4), ("full", 8), ("supplement", 8), ("unfinished_option", 8)],
)
def test_daily_release_allowance_counts_each_send_including_continuations(
    endpoint, tmp_path, monkeypatch, case, limit,
):
    from src.ai.generator import EventGenerator
    from tests.test_narrative_envelopes import OPTIONS, REVIEW
    from tests.test_provider_attempts import Reply

    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    generator = EventGenerator(api_key="test-only", model=endpoint.client.model, use_cache=False)
    generator.ai_client.client = endpoint.client.require_openai_client()
    prefix = "于谦端详着窗前的一本旧书，想起早上的"
    ending = "约定。\n\n窗外有人轻轻敲门。\n\n他放下书，打算先去问个明白。"
    replies = endpoint.replies
    for line in ([] if case == "single" else ["他重新展开旧图。", "他翻开窗边的书。"]):
        replies.extend([Reply(text=prefix, finish="length"), Reply(text=ending + line * 340)])
    replies.extend([Reply(text=prefix, finish="length"), Reply(text=ending), Reply(text=REVIEW)])
    if case == "supplement":
        choices = json.loads(OPTIONS)["options"]
        replies.extend(Reply(text=json.dumps({"options": group})) for group in (choices[:2], choices[2:]))
    elif case == "unfinished_option":
        replies.extend([Reply(text=OPTIONS[:25], finish="length"), Reply(text=OPTIONS[25:])])
    else:
        replies.append(Reply(text=OPTIONS))
    checks = []
    previous = random.getstate()
    try:
        random.seed(0)
        model_smoke._check(
            checks, "daily_opening_delivery", "openai-compatible", generator.ai_client.model,
            lambda: model_smoke._run_daily_opening_check(generator, tmp_path, None),
        )
    finally:
        random.setstate(previous)
    assert len(endpoint.requests) == len(endpoint.events) == limit
    result = checks[0]
    if case in {"single", "full"}:
        assert result["outcome"] == "passed"
        assert len(result["details"]["drafts"]) == (1 if case == "single" else 3)
    else:
        assert result["outcome"] == "failed"
    if result.get("details"):
        assert result["details"]["provider_calls"] == limit
