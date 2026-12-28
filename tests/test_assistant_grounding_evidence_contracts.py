from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.game.assistant_grounding import (
    MAX_EVIDENCE_RECORDS,
    AssistantEvidence,
    AssistantGroundingService,
    EvidenceRecord,
)
import pytest

pytestmark = [pytest.mark.unit]


class _PayloadProvider:
    def __init__(self, payloads: list[Any]):
        self._payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    def generate_completion_json(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._payloads.pop(0)


def _player_state(
    *, character_settings: dict[str, Any] | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        character_settings=character_settings
        or {"profile": {"occupation": "architect"}},
        continuity_ledger={
            "immutable_identities": {
                "Alex River": {
                    "canonical_name": "Alex River",
                    "roles": ["architect"],
                    "relationships": ["player"],
                    "aliases": ["A. River"],
                    "source": {"kind": "character_settings"},
                }
            },
            "timeline": [],
            "completed_events": {},
            "mutable_states": {},
        },
    )


def test_evidence_cap_bounds_verbose_character_settings() -> None:
    settings = {f"detail_{index}": f"value-{index}" for index in range(180)}

    evidence = AssistantEvidence.from_player_state(
        _player_state(character_settings=settings)
    )

    assert len(evidence.records) == MAX_EVIDENCE_RECORDS
    assert all(key.startswith("setting:") for key in evidence.records)


def test_evidence_record_omits_unset_optional_fields_from_serialization() -> None:
    record = EvidenceRecord(
        evidence_id="setting:profile.occupation",
        kind="character_setting",
        subject="profile.occupation",
        fact="architect",
    )

    assert record.to_dict() == {
        "kind": "character_setting",
        "subject": "profile.occupation",
        "fact": "architect",
    }


def test_valid_english_answer_returns_retained_identity_citation() -> None:
    provider = _PayloadProvider(
        [
            {
                "reply": "Alex River is an architect.",
                "citations": ["identity:Alex River"],
                "uncertain": False,
            }
        ]
    )

    result = AssistantGroundingService(provider).answer(
        "Who is Alex River?", _player_state(), language="en"
    )

    assert result.reply == "Alex River is an architect."
    assert result.citations == ["identity:Alex River"]
    assert result.uncertain is False
    assert "Authoritative structured evidence" in provider.calls[0]["system_prompt"]


def test_missing_citations_are_retried_before_a_valid_answer_is_returned() -> None:
    provider = _PayloadProvider(
        [
            {
                "reply": "Alex River is an architect.",
                "citations": [],
                "uncertain": False,
            },
            {
                "reply": "Alex River is an architect.",
                "citations": ["identity:Alex River"],
                "uncertain": False,
            },
        ]
    )

    result = AssistantGroundingService(provider).answer(
        "Who is Alex River?", _player_state(), language="en"
    )

    assert result.uncertain is False
    assert len(provider.calls) == 2
    assert "factual answer had no citations" in provider.calls[1]["prompt"]


def test_invalid_payloads_fall_back_after_all_attempts() -> None:
    provider = _PayloadProvider(
        [
            "not a JSON object",
            {
                "reply": "Alex River earned 900 dollars.",
                "citations": ["identity:Alex River"],
                "uncertain": False,
            },
        ]
    )

    result = AssistantGroundingService(provider).answer(
        "Who is Alex River?", _player_state(), language="en"
    )

    assert result.uncertain is True
    assert result.citations == []
    assert result.reply == (
        "I cannot confirm that from the current authoritative game records."
    )
    assert len(provider.calls) == 2


def test_unknown_english_person_returns_uncertainty_without_provider_call() -> None:
    provider = _PayloadProvider([])

    result = AssistantGroundingService(provider).answer(
        "Who is Jordan Blake?", _player_state(), language="en"
    )

    assert result.uncertain is True
    assert result.citations == []
    assert 'could not find "Jordan Blake"' in result.reply
    assert provider.calls == []


def test_uncertain_payload_is_returned_without_citations() -> None:
    provider = _PayloadProvider(
        [
            {
                "reply": "I cannot verify that from the records.",
                "citations": ["identity:Alex River"],
                "uncertain": True,
            }
        ]
    )

    result = AssistantGroundingService(provider).answer(
        "Who is Alex River?", _player_state(), language="en"
    )

    assert result.reply == "I cannot verify that from the records."
    assert result.citations == []
    assert result.uncertain is True


@pytest.mark.parametrize("question", ["孟将是谁？", "请问孟将是谁？", "我和孟将是什么关系？"])
def test_identity_text_supports_courtesy_name_without_stored_alias(question: str) -> None:
    player = _player_state()
    player.continuity_ledger["immutable_identities"] = {
        "张柬之": {
            "canonical_name": "张柬之",
            "aliases": [],
            "relationships": ["张柬之字孟将，与主角同朝为官。"],
        }
    }
    provider = _PayloadProvider(
        [
            {
                "reply": "孟将是张柬之的字，他与主角同朝为官。",
                "citations": ["identity:张柬之"],
                "uncertain": False,
            }
        ]
    )

    result = AssistantGroundingService(provider, max_attempts=1).answer(question, player)

    assert not result.uncertain
    assert result.citations == ["identity:张柬之"]
    assert "张柬之字孟将" in provider.calls[0]["system_prompt"]
    assert player.continuity_ledger["immutable_identities"]["张柬之"]["aliases"] == []


def test_person_evidence_survives_full_settings_and_rejects_unrelated_citation() -> None:
    player = _player_state(character_settings={str(i): "建筑师" for i in range(180)})
    player.continuity_ledger["timeline"] = [
        {"event_id": "late", "status": "committed", "summary": "苏敏是来访的摄影师。"}
    ]
    provider = _PayloadProvider(
        [
            {"reply": "苏敏是建筑师。", "citations": ["setting:0"], "uncertain": False},
            {"reply": "苏敏是摄影师。", "citations": ["event:late"], "uncertain": False},
        ]
    )

    result = AssistantGroundingService(provider).answer("苏敏是谁？", player)

    assert result.citations == ["event:late"]
    assert len(provider.calls) == 2
    prompt = provider.calls[0]["system_prompt"]
    assert "[event:late]" in prompt
    assert sum(line.startswith("[") for line in prompt.splitlines()) == MAX_EVIDENCE_RECORDS


def test_description_and_explicit_alias_are_visible_when_settings_fill_cap() -> None:
    player = _player_state(character_settings={str(i): "other" for i in range(180)})
    player.continuity_ledger["immutable_identities"]["Alex River"]["description"] = "Studio founder"
    provider = _PayloadProvider(
        [
            {
                "reply": "A. River is the studio founder.",
                "citations": ["identity:Alex River"],
                "uncertain": False,
            }
        ]
    )

    result = AssistantGroundingService(provider).answer("Who is A. River?", player, language="en")

    assert not result.uncertain
    prompt = provider.calls[0]["system_prompt"]
    assert "Studio founder" in prompt and "A. River" in prompt


def test_filtered_or_uncommitted_mentions_cannot_authorize_a_person() -> None:
    player = _player_state()
    player.current_event_data = {"event_description": "李华是医生。"}
    player.continuity_ledger["timeline"] = [
        {"event_id": "one", "status": "pending", "summary": "李华是医生。"},
        {"event_id": "two", "status": "committed", "summary": "李华账户余额为50000元。"},
        {"event_id": "李华", "status": "committed", "summary": "故事开始了。"},
    ]
    result = AssistantGroundingService(_PayloadProvider([])).answer("李华是谁？", player)
    assert result.uncertain and "没有找到" in result.reply


def test_initial_premise_does_not_evict_the_only_matching_setting() -> None:
    settings = {str(i): "other" for i in range(MAX_EVIDENCE_RECORDS)}
    settings["family"] = "林涛是弟弟。"
    player = _player_state(character_settings=settings)
    player.life_vision = "一家人住在宁波。"
    provider = _PayloadProvider(
        [
            {
                "reply": "林涛是弟弟。",
                "citations": ["setting:family"],
                "uncertain": False,
            }
        ]
    )
    result = AssistantGroundingService(provider).answer("林涛是谁？", player)
    assert not result.uncertain
    assert "initial:life_vision" in provider.calls[0]["system_prompt"]
