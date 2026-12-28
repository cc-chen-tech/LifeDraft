"""Verify answers across multiple speakers and pending day boundaries."""

from __future__ import annotations

import copy

import pytest

from src.game.assistant_grounding import AssistantGroundingService
from src.game.daily_timeline import build_daily_timeline

pytestmark = [pytest.mark.unit]


class _Provider:
    def __init__(self, *replies):
        self.replies = replies
        self.calls = []

    def generate_completion_json(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies[len(self.calls) - 1]
        return (
            reply
            if isinstance(reply, dict)
            else {
                "reply": reply,
                "citations": ["event:one"],
                "uncertain": False,
            }
        )


def _game():
    return {
        "timeline": build_daily_timeline(start_date="2026-04-05", day_index=1),
        "current_event_data": {
            "story_date": "2026-04-06",
            "event_description": "未结算的正文。",
            "options": [{"text": "不公开的推荐项", "likely_choice": True}],
        },
        "continuity_ledger": {
            "immutable_identities": {"林岚": {}, "苏敏": {}},
            "timeline": [
                {
                    "event_id": "one",
                    "date_info": {"day_index": 0, "story_date": "2026-04-05"},
                    "status": "committed",
                    "summary": (
                        "苏敏点头：“我亲笔记录。”"
                        "林岚把稿子读完，叩了叩桌子，才抬眼：“照此誊清。一个字也不能改。”"
                    ),
                    "choice": "把稿子留在纸坊",
                }
            ],
        },
    }


@pytest.mark.parametrize("has_options", [True, False])
@pytest.mark.parametrize(
    "message", ["今天的选择是什么？", "我今天选了第几项？", "今天我做了什么选择？"]
)
def test_unsettled_day_does_not_imply_that_no_options_are_visible(message, has_options):
    player = _game()
    if not has_options:
        player.pop("current_event_data")
    before = copy.deepcopy(player)
    provider = _Provider({"reply": "今天选项还没出现。", "uncertain": True})
    answer = AssistantGroundingService(provider).answer(message, player)
    assert "选择" in answer.reply and "选项" not in answer.reply
    assert "2026-04-06" in answer.reply
    assert answer.citations == ["timeline:current"]
    assert not provider.calls and player == before


def test_today_and_yesterday_dependent_question_still_uses_actual_history():
    provider = _Provider("昨天你选了把稿子留在纸坊。今天尚未记录选择。")
    answer = AssistantGroundingService(provider).answer("昨天我选了什么？今天呢？", _game())
    assert "留在纸坊" in answer.reply
    assert len(provider.calls) == 1
    assert "不公开的推荐项" not in provider.calls[0]["system_prompt"]


@pytest.mark.parametrize(
    "wrong",
    [
        "是苏敏。她负责记录，还说“一个字也不能改”。",
        "苏敏说：“一个字也不能改。”",
        {"reply": "苏敏说“一个字也不能改”。", "uncertain": True},
    ],
)
def test_speech_in_same_scene_by_someone_else_is_not_evidence(wrong):
    provider = _Provider(wrong, "是苏敏。她说“我亲笔记录”。")
    result = AssistantGroundingService(provider).answer("当时是谁亲笔记录？", _game())
    assert len(provider.calls) == 2
    assert not result.uncertain and result.reply == "是苏敏。她说“我亲笔记录”。"


@pytest.mark.parametrize(
    "reply",
    [
        "林岚说“一个字也不能改”。",
        "苏敏负责记录，林岚说“一个字也不能改”。",
        "苏敏说“我亲笔记录”，林岚说“一个字也不能改”。",
    ],
)
def test_a_quote_by_the_actual_speaker_is_supported(reply):
    provider = _Provider(reply)
    result = AssistantGroundingService(provider).answer("当时说了什么？", _game())
    assert result.reply == reply and not result.uncertain


def test_ambiguous_repeated_dialogue_does_not_override_supported_speaker():
    player = _game()
    player["continuity_ledger"]["timeline"][0]["summary"] += "苏敏也说：“一个字也不能改。”"
    provider = _Provider("苏敏也说“一个字也不能改”。")
    result = AssistantGroundingService(provider).answer("苏敏说了什么？", player)
    assert not result.uncertain


def test_daily_request_keeps_the_output_format_next_to_the_question():
    provider = _Provider("林岚说稿子一个字也不能改。")
    question = "林岚交代了什么？"
    AssistantGroundingService(provider).answer(question, _game())
    prompt = provider.calls[0]["prompt"]
    assert prompt.startswith(question) and "JSON" in prompt and "citations" in prompt


def test_structured_delivery_is_opt_in_and_reaches_the_provider():
    import json

    import httpx
    import openai

    from src.ai.generator import EventGenerator

    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        payload = {"reply": "苏敏亲笔记录。", "citations": ["event:one"], "uncertain": False}
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "model": body["model"],
                "created": 1,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(payload)},
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        generator = EventGenerator(api_key="test", use_cache=False)
        generator.ai_client.client = openai.OpenAI(
            api_key="test", base_url="https://example.test/v1", http_client=transport, max_retries=0
        )
        answer = AssistantGroundingService(generator).answer("当时是谁亲笔记录？", _game())
        generator.generate_completion_json(prompt="unrelated JSON")
    assert not answer.uncertain
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in requests[1]


@pytest.mark.parametrize(
    "message", ["我做过哪些不按推荐走的选择？按时间列出来。", "哪几次我没有选推荐项？"]
)
def test_complete_list_of_skipped_recommendations_uses_each_saved_decision_once(message):
    from tests.test_assistant_history import _settled

    player = _settled()
    provider = _Provider({"reply": "全都采纳了。", "uncertain": True})
    result = AssistantGroundingService(provider).answer(message, player)
    assert not result.uncertain and not provider.calls
    assert "0690-08-13" in result.reply and "请苏敏留下核对纸样" in result.reply
    assert "event:daily-first" in result.citations


def test_filtered_choice_does_not_leak_through_a_recommendation_list():
    from tests.test_assistant_history import _settled

    player = _settled("支付10元买书")
    provider = _Provider({"reply": "具体选择内容无法确认。", "uncertain": True})
    result = AssistantGroundingService(provider).answer("哪几次我没有选推荐项？", player)
    assert "10元" not in result.reply and "10元" not in str(provider.calls)


def test_large_list_labels_omitted_items_instead_of_claiming_all_are_visible():
    from tests.test_assistant_history import _long_game

    player = _long_game()
    for row in player["day_history"]:
        row["recommendation_selected"] = False
    provider = _Provider({"reply": "只做了七次。", "uncertain": True})
    result = AssistantGroundingService(provider).answer("哪几次我没有选推荐项？", player)
    assert "671" in result.reply and "部分" in result.reply
    assert not provider.calls and len(result.citations) < 40


@pytest.mark.parametrize(
    "denial", ["并没有说", "没说", "并未亲口说", "未说", "从来没有说", "不曾说"]
)
def test_correcting_a_mistaken_speaker_is_not_an_attribution(denial):
    reply = f"苏敏{denial}“一个字也不能改”。这句话是林岚说的。"
    provider = _Provider(reply, reply)
    result = AssistantGroundingService(provider).answer("苏敏说过一个字也不能改吗？", _game())
    assert result.reply == reply and not result.uncertain and len(provider.calls) == 1


def test_negation_in_a_different_clause_does_not_hide_a_conflicting_attribution():
    provider = _Provider(
        "林岚没有动笔，苏敏却说“一个字也不能改”。",
        "林岚说“一个字也不能改”。",
    )
    result = AssistantGroundingService(provider).answer("谁叮嘱一个字也不能改？", _game())
    assert not result.uncertain and len(provider.calls) == 2


@pytest.mark.parametrize("reply", ["这张纸样，应是去年入库的。", "林岚曾两次说要保留纸样。"])
def test_an_adverb_before_a_verb_is_not_a_new_person(reply):
    game = _game()
    game["continuity_ledger"]["timeline"][0][
        "summary"
    ] = "林岚说要保留纸样，去年就入库了。林岚后来又说了一次要保留纸样。"
    provider = _Provider(reply, reply)
    result = AssistantGroundingService(provider).answer("纸样是怎么回事？", game)
    assert not result.uncertain
