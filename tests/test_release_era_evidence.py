"""A release fixture must explain which term blocked a draft without changing its retry."""

import json
import logging

import pytest

from src.observability.diagnostics import diagnostic_context
from src.observability.validation_evidence import decrypt_validation_evidence
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.integration


def test_smoke_rejects_then_publishes_once_and_seals_only_the_matching_context(monkeypatch, caplog):
    monkeypatch.setenv("DIAGNOSTIC_EVIDENCE_KEY", "era-qa-secret")
    caplog.set_level(logging.INFO, logger="diagnostic")
    draft = "林岚给铜钱草浇水。" + "窗外雨声不停。" * 38 + "她付了三枚铜钱。" + "海风吹过。" * 44
    revised = "林岚放下借阅簿，循着潮声来到长廊。门口的长椅上落着一只纸袋，里面露出半张信笺。"
    review = json.dumps({"issues": [], "should_retry": False})
    options = json.dumps({"options": [
        {"text": label, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, label in enumerate(("拿起信笺", "回阅览室找人", "沿长廊继续向前"))
    ]}, ensure_ascii=False)
    with diagnostic_context(user_id=7, feature="release_model_smoke", operation="round_generation"):
        with round_settings(), round_transport(draft, revised, review, options) as run:
            generate, args, tracker, requests, chunks = run
            result = generate(**args)
    assert chunks == [result.event_description] == [revised]
    assert len(requests) == 4
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 1, 1)
    records = [getattr(record, "event_data", {}) for record in caplog.records]
    sealed, = [r for r in records if r.get("event") == "story_validation_evidence" and r["phase"] == "finding"]
    assert "三枚铜钱" not in json.dumps(records, ensure_ascii=False)
    document = decrypt_validation_evidence(sealed, user_id=7, operation_id=sealed["operation_id"])
    item, = [entry for entry in document["issues"] if entry["code"] == "ERA_MISMATCH"]
    assert item["evidence"] == "铜钱"
    assert "三枚铜钱" in item["evidence_context"] and "铜钱草" not in item["evidence_context"]
