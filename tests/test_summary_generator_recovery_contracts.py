"""Local contracts for summary response normalization and recovery fields."""

import json

import pytest

from src.ai.summary_generator import SummaryGenerator
from src.ai.utils import extract_json
from src.game.world_projection_schema import WorldProjectionExtractionError

pytestmark = [pytest.mark.unit]



class _DeterministicSummaryClient:
    def __init__(self, responses: list[str]):
        self.responses = responses

    def call(self, **_kwargs: object) -> str:
        return self.responses.pop(0)


class _TimedOutProjectionClient:
    def call(self, **_kwargs: object) -> str:
        raise TimeoutError("provider timeout")

    def call_json(self, **_kwargs: object) -> object:
        raise TimeoutError("provider timeout")


class _ScriptedProjectionClient:
    def __init__(self, responses: list[object]):
        self.responses = responses
        self.calls = 0

    def call(self, **_kwargs: object) -> str:
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return str(response)

    def call_json(self, **kwargs: object) -> object:
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return extract_json(str(response))


class _ScriptedJsonProjectionClient:
    def __init__(self, responses: list[object]):
        self.responses = responses
        self.calls: list[dict[str, object]] = []

    def call_json(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_story_compression_keeps_structured_updates_and_cleans_summary_artifacts() -> (
    None
):
    client = _DeterministicSummaryClient(
        [
            json.dumps(
                {
                    "summary": '```json\n{"summary":"林岚完成了档案核验。"}',
                    "storyline_updates": [{"id": "archive", "status": "advanced"}],
                    "fact_updates": [{"subject": "林岚", "fact": "掌握线索"}],
                    "event_concluded": False,
                    "foreshadowing_seeds": ["旧书院的钥匙"],
                    "habit_updates": [{"character": "林岚", "habit": "核验来源"}],
                }
            )
        ]
    )

    result = SummaryGenerator(client).compress_story(
        story="林岚在旧书院核对档案。",
        choice="继续追查",
        language="zh",
    )

    assert result == {
        "summary": "林岚完成了档案核验。",
        "storyline_updates": [{"id": "archive", "status": "advanced"}],
        "fact_updates": [{"subject": "林岚", "fact": "掌握线索"}],
        "event_concluded": False,
        "foreshadowing_seeds": ["旧书院的钥匙"],
        "habit_updates": [{"character": "林岚", "habit": "核验来源"}],
    }


def test_split_summary_paths_fill_missing_world_categories_with_empty_lists() -> None:
    narrative_client = _DeterministicSummaryClient(
        [json.dumps({"summary": "Ada reviewed the archive.", "event_concluded": True})]
    )
    world_client = _DeterministicSummaryClient(
        [json.dumps({"fact_updates": [{"subject": "Ada", "fact": "has the key"}]})]
    )

    narrative = SummaryGenerator(narrative_client).compress_narrative(
        story="Ada reviewed the archive.", choice="wait", language="en"
    )
    world = SummaryGenerator(world_client).extract_world_updates(
        story="Ada reviewed the archive.", choice="wait", language="en"
    )

    assert narrative == {
        "summary": "Ada reviewed the archive.",
        "event_concluded": True,
        "storyline_updates": [],
    }
    assert world["fact_updates"] == [{"subject": "Ada", "fact": "has the key"}]
    assert world["foreshadowing_seeds"] == []
    assert world["habit_updates"] == []
    assert world["location_updates"] == []
    assert world["career_updates"] == []
    assert world["commitment_updates"] == []
    assert world["causal_updates"] == []


def test_weekly_summary_filters_invalid_bonus_effects_without_losing_summary() -> None:
    client = _DeterministicSummaryClient(
        [
            json.dumps(
                {
                    "summary": "本周完成了关键访谈。",
                    "bonus_effects": {
                        "energy": -8,
                        "mood": 99,
                        "knowledge": 6.8,
                        "wealth": "invalid",
                    },
                }
            )
        ]
    )

    result = SummaryGenerator(client).generate_weekly_summary(
        rounds=[{"story": "林岚完成访谈"}], character_settings={}, language="zh"
    )

    assert result == {
        "summary": "本周完成了关键访谈。",
        "bonus_effects": {"energy": -8, "knowledge": 6},
    }


def test_combined_postprocess_returns_both_narrative_and_world_fields() -> None:
    """P1-成本优化：compress_and_extract 一次调用同时返回 narrative 与 world 字段。"""
    client = _DeterministicSummaryClient(
        [
            json.dumps(
                {
                    "summary": "林岚在旧书院找到了钥匙，并决定追查档案去向。",
                    "event_concluded": False,
                    "storyline_updates": [
                        {"action": "new", "description": "追查档案去向"}
                    ],
                    "fact_updates": [
                        {"action": "new", "subject": "旧书院", "fact": "藏有钥匙"}
                    ],
                    "foreshadowing_seeds": [],
                    "habit_updates": [],
                    "location_updates": [],
                    "career_updates": [],
                    "commitment_updates": [],
                    "causal_updates": [],
                },
                ensure_ascii=False,
            )
        ]
    )

    result = SummaryGenerator(client).compress_and_extract(
        story="林岚走进旧书院，在角落发现一枚铜钥匙。",
        choice="拿起钥匙",
        language="zh",
        pending_storylines=None,
        established_facts=None,
        character_habits=None,
    )

    assert "summary" in result
    assert result["event_concluded"] is False
    assert result["storyline_updates"][0]["action"] == "new"
    assert result["fact_updates"][0]["subject"] == "旧书院"
    for key in (
        "foreshadowing_seeds",
        "habit_updates",
        "location_updates",
        "career_updates",
        "commitment_updates",
        "causal_updates",
    ):
        assert result[key] == []


def test_combined_postprocess_falls_back_deterministically_on_failure() -> None:
    """P1-成本优化：合并调用失败时返回确定性兜底，包含全部字段。"""
    client = _DeterministicSummaryClient(["not-json-at-all"])

    result = SummaryGenerator(client).compress_and_extract(
        story="林岚在旧书院整理档案。",
        choice="继续整理",
        language="zh",
    )

    assert result["event_concluded"] is True
    assert result["summary"]
    assert result["storyline_updates"] == []
    assert result["fact_updates"] == []
    assert result["causal_updates"] == []


def test_combined_postprocess_prompt_embeds_story_once_with_both_schemas() -> None:
    """P1-成本优化：合并 prompt 只嵌入一次故事正文，且包含两套字段要求。"""
    from config.prompts import get_combined_choice_postprocess_prompt

    prompt = get_combined_choice_postprocess_prompt(
        story="林岚在旧书院发现铜钥匙。",
        choice="拿起钥匙",
        language="zh",
        pending_storylines=None,
        established_facts=None,
        character_habits=None,
    )

    assert prompt.count("林岚在旧书院发现铜钥匙。") == 1
    assert '"summary"' in prompt
    assert '"storyline_updates"' in prompt
    assert '"fact_updates"' in prompt
    assert '"causal_updates"' in prompt
    assert "只返回JSON" in prompt


def test_daily_projection_provider_timeout_raises_instead_of_returning_empty() -> None:
    generator = SummaryGenerator(_TimedOutProjectionClient())

    with pytest.raises(WorldProjectionExtractionError) as caught:
        generator.extract_daily_world_projection(
            "黑袍人抵达东海。",
            [{"text": "进入龙宫"}],
            {"character_locations": {"黑袍人": {"location": "花果山"}}},
            language="zh",
        )

    assert caught.value.code == "provider_timeout"


def test_daily_projection_makes_two_failed_calls_and_keeps_last_error_code() -> None:
    client = _ScriptedProjectionClient([TimeoutError("first"), "not json"])

    with pytest.raises(WorldProjectionExtractionError) as caught:
        SummaryGenerator(client).extract_daily_world_projection(
            "两人在院中闲谈天气。", [], {}, language="zh"
        )

    assert client.calls == 2
    assert caught.value.code == "invalid_json"


def test_daily_projection_treats_empty_json_result_as_a_retryable_extraction_error() -> None:
    client = _ScriptedJsonProjectionClient([None, None])

    with pytest.raises(WorldProjectionExtractionError) as caught:
        SummaryGenerator(client).extract_daily_world_projection(
            "两人在院中闲谈天气。", [], {}, language="zh"
        )

    assert len(client.calls) == 2
    assert caught.value.code == "invalid_json"
    assert "empty response" in str(caught.value)


def test_daily_projection_retries_once_then_returns_typed_payload() -> None:
    client = _ScriptedProjectionClient(
        [
            "not json",
            json.dumps({"schema_version": 1, "story_patch": {}, "option_patches": {}}),
        ]
    )

    payload = SummaryGenerator(client).extract_daily_world_projection(
        "两人在院中闲谈天气。", [], {}, language="zh"
    )

    assert client.calls == 2
    assert payload.no_change is True
    assert payload.option_patches == {}


def test_daily_projection_uses_shared_json_call_without_generic_recovery() -> None:
    client = _ScriptedJsonProjectionClient(
        [
            {
                "schema_version": 1,
                "story_patch": {},
                "option_patches": {},
            }
        ]
    )

    payload = SummaryGenerator(client).extract_daily_world_projection(
        "两人在院中闲谈天气。", [], {}, language="zh"
    )

    assert payload.no_change is True
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["temperature"] == 0.5
    assert call["max_tokens"] == 4096
    assert call["thinking"] is False
    assert call["allow_truncation_recovery"] is False


@pytest.mark.parametrize("summary", [
    None, "", "。", "主角" * 500, "账户余额为50000元。", "无法生成总结。", "N/A", "[object Object]",
    '["Hello"]', '{"summary": "hello", "bonus_effects": {}}', "本周充实而忙碌。",
    "Review unavailable.", "她收到了五千元。",
])
def test_invalid_weekly_summary_cannot_apply_a_bonus(summary):
    payload = json.dumps({"summary": summary, "bonus_effects": {"energy": True, "mood": -10}})
    client = _ScriptedProjectionClient([payload, payload])
    result = SummaryGenerator(client).generate_weekly_summary([{"story": "开学。"}], {}, "zh")
    assert client.calls == 2
    assert result["bonus_effects"] == {}
    assert "50000" not in result["summary"]


def test_weekly_summary_rejects_boolean_bonus_without_losing_valid_changes():
    response = {"summary": "她完成了学业。", "bonus_effects": {"energy": True, "mood": -10}}
    result = SummaryGenerator(_DeterministicSummaryClient([json.dumps(response)])).generate_weekly_summary(
        [{"summary": "她毕业了。"}], {}, "zh"
    )
    assert result["bonus_effects"] == {"mood": -10}


def test_narrative_overflow_placeholder_cannot_complete_daily_extraction():
    response = json.dumps({"summary": "主角" * 500})
    client = _ScriptedProjectionClient([response, response])
    result = SummaryGenerator(client).compress_narrative("故事。", "离开", "zh")
    assert result.get("extraction_failed") and client.calls == 2


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("yearly", [False, True])
def test_oversized_period_includes_each_raw_day_and_choice_before_merging(language, yearly):
    from src.ai.budgets import format_information_budget_requirement

    class Client:
        def __init__(self):
            self.prompts = []

        def call_with_retry(self, **kwargs):
            self.prompts.append(kwargs["user_prompt"])
            return "她走进图书馆。" if language == "zh" else "She visited the library."

    client = Client()
    generator = SummaryGenerator(client)
    dates = {"timeline_version": 2, "current_date": "2026-12-31"}
    stories = [f"day-{i}" + "查找资料。" * 400 for i in range(28)]
    decisions = [{"choice": f"choice[{i}]"} for i in range(28)]
    if yearly:
        generator.generate_yearly_summary(
            [{"start_day": i, "end_day": i, "summary": story + decisions[i]["choice"]}
             for i, story in enumerate(stories)],
            language=language, game_date_info=dates,
        )
    else:
        generator.generate_four_week_summary(stories, decisions, language=language, game_date_info=dates)
    assert len(client.prompts) > 2
    assert all(len(prompt) <= 25_000 for prompt in client.prompts)
    assert all(x not in "".join(client.prompts) for x in ("100–150", "200–300"))
    assert client.prompts[-1].count(format_information_budget_requirement("year" if yearly else "month", language)) == 1
    for i, story in enumerate(stories):
        assert "".join(client.prompts[:-1]).count(story) == 1
        assert "".join(client.prompts[:-1]).count(decisions[i]["choice"]) == 1
    assert client.prompts[-1].count("图书馆" if language == "zh" else "library") == len(client.prompts) - 1


def test_weekly_summary_keeps_full_continuation_and_uses_a_single_consistent_budget():
    from config.prompts import get_weekly_summary_prompt

    continuation = "图书馆里很安静。" * 100 + "在最后一页找到旧友的地址。"
    prompt = get_weekly_summary_prompt([{
        "event_description": "旧书被送回。", "summary": "她还书。", "choice": "翻阅",
        "story_continuation": continuation,
    }], {}, "zh")
    assert "旧书被送回。" in prompt and continuation in prompt
    assert "80-160字" in prompt and "200字" not in prompt


def test_period_failure_cannot_reduce_only_the_successful_inputs():
    class Client:
        def __init__(self):
            self.prompts = []

        def call_with_retry(self, **kwargs):
            self.prompts.append(kwargs["user_prompt"])
            return "已找到地址。" if len(self.prompts) == 1 else "抱歉，我无法生成。"

    client = Client()
    result = SummaryGenerator(client).generate_four_week_summary(
        ["雪" * 15000] * 3, [{"choice": "出发"}] * 3,
        game_date_info={"timeline_version": 2, "current_date": "2026-12-31"},
    )
    assert result == "这4周平静地度过了。"
    assert len(client.prompts) == 2


@pytest.mark.parametrize("method", ["compress_narrative", "compress_story", "compress_and_extract"])
@pytest.mark.parametrize("reply", [json.dumps({"summary": None}), "她的账户余额为50000元。"])
def test_compression_recovery_removes_balances_and_keeps_qualitative_story(method, reply):
    service = SummaryGenerator(_DeterministicSummaryClient([reply, reply]))
    result = getattr(service, method)("她来到银行，账户余额为50000元。", "离开", "zh")
    assert "银行" in result["summary"]
    assert "50000" not in result["summary"]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_actual_story_summary_prompts_do_not_conflict(language):
    requests = []

    class Client:
        def call(self, **kwargs):
            requests.append(kwargs)
            return '{"summary": "Lin left."}'

    SummaryGenerator(Client()).compress_story("Lin looked up.", "Leave.", language)
    assert len(requests) == 1
    assert "500" not in requests[0]["system_prompt"]
    assert "500" not in requests[0]["user_prompt"]


def test_reduction_passes_complete_intermediate_sentences_to_parent():
    prompts = []
    full = "她搬入新家。" + "檐下的雨滴答作响，" * 39 + "最后遗失了钥匙。"

    class Client:
        def call_with_retry(self, **kwargs):
            prompts.append(kwargs["user_prompt"])
            return full if len(prompts) <= 2 else "她在搬家时遗失了钥匙。"

    result = SummaryGenerator(Client()).generate_four_week_summary(
        ["云" * 15000, "雨" * 15000], [{"choice": "出发"}] * 2,
        game_date_info={"timeline_version": 2, "current_date": "2026-12-31"},
    )
    assert result == "她在搬家时遗失了钥匙。"
    assert len(prompts) == 3 and prompts[-1].count(full) == 2


@pytest.mark.parametrize("text", [
    "[2025-02-23] He delivered his manuscript.",
    "[Days 1–28] She found her balance.",
    "[天数 1–28] 她完成了作业。",
])
def test_date_labels_in_narrative_prose_are_not_json_arrays(text):
    payload = json.dumps({"summary": text, "bonus_effects": {"mood": 2}})
    result = SummaryGenerator(_DeterministicSummaryClient([payload])).generate_weekly_summary(
        [{"story": "开学。"}], {}, "zh"
    )
    assert result == {"summary": text, "bonus_effects": {"mood": 2}}
