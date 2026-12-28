"""Rejected model evidence is recoverable without exposing private text in logs."""
import json
import logging

import pytest

from config.logging_config import JsonLogFormatter
from src.observability.diagnostics import diagnostic_context
from src.observability.validation_evidence import emit_validation_evidence, decrypt_validation_evidence

pytestmark = pytest.mark.unit


def test_rejection_can_be_investigated_and_keeps_relative_date_context(monkeypatch, caplog):
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-a")
    caplog.set_level(logging.INFO)
    with diagnostic_context(user_id=7, game_id=31, operation_id="story:31", attempt_id="story:31:2"):
        payload = emit_validation_evidence("consistency_repair", [{
            "code": "date_mismatch", "description": "当前八月，正文写成二月",
            "evidence": "二月", "repair_instruction": "修正日期", "severity": "CRITICAL",
        }], story_text="粮食只够支应到明年二月，但今天仍是八月。")
    rendered = json.dumps([json.loads(JsonLogFormatter().format(r)) for r in caplog.records], ensure_ascii=False)
    assert "明年二月" not in rendered and "修正日期" not in rendered
    recovered = decrypt_validation_evidence(payload, user_id=7, operation_id="story:31")
    assert recovered["issues"][0]["description"] == "当前八月，正文写成二月"
    assert "明年二月" in recovered["issues"][0]["evidence_context"]
    assert recovered["attempt_id"] == "story:31:2"
    assert recovered["game_id"] == 31
    assert payload["encrypted_evidence"] in rendered


def test_owner_and_request_must_match_authenticated_encrypted_record(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-a")
    with diagnostic_context(user_id=7, operation_id="story:31"):
        payload = emit_validation_evidence("quick", [{"description": "私密拒稿"}])
    for uid, operation in [(8, "story:31"), (7, "story:32")]:
        with pytest.raises(ValueError, match="identity"):
            decrypt_validation_evidence(payload, user_id=uid, operation_id=operation)
    tampered = {**payload, "user_id": 8}
    with pytest.raises(ValueError, match="identity"):
        decrypt_validation_evidence(tampered, user_id=8, operation_id="story:31")


def test_wrong_key_cannot_decrypt(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-a")
    with diagnostic_context(user_id=7, operation_id="story:31"):
        payload = emit_validation_evidence("quick", [{"description": "私密拒稿"}])
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-b")
    with pytest.raises(ValueError, match="key"):
        decrypt_validation_evidence(payload, user_id=7, operation_id="story:31")


def test_evidence_is_bounded_and_credentials_redacted_before_encryption(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-a")
    monkeypatch.setenv("OPENAI_API_KEY", "test-live-credential-value")
    with diagnostic_context(user_id=7, operation_id="story:31"):
        payload = emit_validation_evidence("quick", [{
            "description": "Authorization: Bearer abc-secret sk-secret test-live-credential-value " + "秘" * 2000,
            "prompt": "must not be retained", "evidence": "秘" * 2000,
        }] * 100, story_text="秘" * 100000)
    recovered = decrypt_validation_evidence(payload, user_id=7, operation_id="story:31")
    serialized = json.dumps(recovered, ensure_ascii=False)
    assert all(s not in serialized for s in ["abc-secret", "sk-secret", "test-live-credential-value", "must not be retained"])
    assert len(payload["encrypted_evidence"]) < 32768
    assert recovered["truncated_issue_count"] > 0


def test_missing_key_is_observable_without_losing_generation(monkeypatch, caplog):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("DIAGNOSTIC_EVIDENCE_KEY", raising=False)
    caplog.set_level(logging.INFO)
    payload = emit_validation_evidence("quick", [{"description": "private rejected story"}])
    assert payload["outcome"] == "failed"
    assert payload["error_code"] == "validation_evidence_unavailable"
    assert "private rejected story" not in caplog.text


def test_operator_reader_filters_two_users_and_rotated_duplicates(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from scripts.read_validation_evidence import read_evidence
    monkeypatch.setenv("JWT_SECRET", "test-evidence-key-a")

    def record(user):
        with diagnostic_context(user_id=user, operation_id=f"story:{user}"):
            return emit_validation_evidence("quick", [{"description": f"user {user} rejected"}])
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(record, [7, 8]))
    path = tmp_path / "app.log"
    path.write_text("legacy line\n" + "\n".join(json.dumps(row) for row in rows))
    recovered = list(read_evidence([path, path], user_id=7, operation_id="story:7"))
    assert len(recovered) == 1
    assert recovered[0]["issues"][0]["description"] == "user 7 rejected"


def test_encryption_failure_has_a_terminal_diagnostic(monkeypatch, caplog):
    import src.observability.validation_evidence as module

    def fail():
        raise OSError("private backend failure")
    monkeypatch.setattr(module, "_cipher", fail)
    caplog.set_level(logging.INFO)
    payload = emit_validation_evidence("repair", [{"description": "private story"}])
    assert payload["error_code"] == "validation_evidence_unavailable"
    assert payload["exception_type"] == "OSError"
    assert "private" not in caplog.text


def _era_record(text, *, feature="release_model_smoke", operation="round_generation",
                phase="finding", message=None, evidence="", era="古代唐朝"):
    from src.ai.quick_validator import quick_validate_story

    quick = quick_validate_story(text, {"era": {"era_description": era}})
    finding, = (f for f in quick.findings if f.code == "ERA_MISMATCH")
    assert not finding.evidence
    item = {"code": finding.code, "description": message or finding.message,
            "evidence": evidence, "severity": finding.severity.value}
    with diagnostic_context(user_id=7, operation_id="story:31", feature=feature, operation=operation):
        payload = emit_validation_evidence(phase, [item], story_text=text)
    assert "拿铁" not in json.dumps(payload, ensure_ascii=False)
    return decrypt_validation_evidence(payload, user_id=7, operation_id="story:31")["issues"][0]


@pytest.mark.parametrize("era,normal,hit,word", [
    ("古代唐朝", "他拿铁锤。", "他喝了一杯拿铁。", "拿铁"),
    ("古代唐朝", "他拿铁锹。", "他拿铁壶去灶边。", "拿铁"),
    ("古代唐朝", "他身手机敏。", "他从怀里掏出手机。", "手机"),
    ("2026年上海", "她浇了铜钱草。", "她花了三枚铜钱。", "铜钱"),
    ("2026年上海", "校长安排妥当。", "他到了长安。", "长安"),
])
def test_synthetic_era_evidence_tracks_the_unmasked_match(monkeypatch, era, normal, hit, word):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    text = normal * 4 + "沿街缓行。" * 57 + hit + "屋檐低垂。" * 57
    issue = _era_record(text, era=era)
    assert issue["evidence"] == word
    assert hit in issue["evidence_context"]
    assert normal not in issue["evidence_context"]
    assert len(issue["evidence_context"]) <= 120 + len(word)


@pytest.mark.parametrize("options", [
    {"feature": "daily_story"}, {"operation": "edit_story"}, {"phase": "consistency"},
    {"message": "检测到现代元素: 手机"}, {"message": "拿铁"},
])
def test_no_inferred_context_outside_exact_synthetic_match(monkeypatch, options):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    issue = _era_record("他端起一杯拿铁。", **options)
    assert issue["evidence"] == issue["evidence_context"] == ""


def test_existing_evidence_takes_precedence_over_the_detector(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    issue = _era_record("他端起一杯拿铁。", evidence="端起")
    assert issue["evidence"] == "端起"


def test_inferred_context_does_not_reveal_a_credential_crossing_the_window(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "credential-start-private-tail")
    text = "河面平静。" * 48 + "credential-start-private-tail" + "水" * 46 + "拿铁" + "路" * 200
    issue = _era_record(text)
    assert "private-tail" not in issue["evidence_context"]


def test_inferred_excerpt_cannot_be_enabled_by_call_arguments(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    payload = emit_validation_evidence(
        "finding", [{"code": "ERA_MISMATCH", "description": "检测到现代元素: 拿铁"}],
        story_text="他端起一杯拿铁。", feature="release_model_smoke", operation="round_generation",
        user_id=7, operation_id="story:31",
    )
    entry = decrypt_validation_evidence(payload, user_id=7, operation_id="story:31")["issues"][0]
    assert entry["evidence"] == entry["evidence_context"] == ""


def test_sealed_context_belongs_to_the_first_reported_rule(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    entry = _era_record("她点了拿铁。" + "海风吹过。" * 39 + "她拿起手机。")
    assert entry["evidence"] == "手机"
    assert "她拿起手机" in entry["evidence_context"] and "拿铁" not in entry["evidence_context"]
