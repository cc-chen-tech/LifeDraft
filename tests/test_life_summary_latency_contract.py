"""Latency contracts for the on-demand life-summary endpoint."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.api.routers.gameplay import summary
from src.api import deps as _deps
from src.api.schemas import GenerateSummaryRequest
from src.database.singletons import get_game_db
from src.utils.financial_narrative import (
    contains_precise_financial_fact,
    contains_tracked_wealth_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("story_edit_db")]


class RecordingSummaryGenerator:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def generate_completion(self, **kwargs: object) -> str:
        self.calls.append(kwargs)
        return "第1周，林晓完成了项目调研，并决定继续查证。"


class TimedOutSummaryGenerator:
    def generate_completion(self, **_kwargs: object) -> str:
        raise TimeoutError("provider deadline exceeded")


class UnsafeSummaryGenerator:
    def __init__(self, response: str) -> None:
        self.response = response

    def generate_completion(self, **_kwargs: object) -> str:
        return self.response


def test_life_summary_uses_a_short_provider_deadline(monkeypatch) -> None:
    """A user-visible summary must not inherit the five-minute general AI timeout."""
    generator = RecordingSummaryGenerator()
    player = SimpleNamespace(
        week=0,
        round_history=[
            {
                "week": 0,
                "round": 0,
                "event_description": "林晓完成了项目调研。",
                "story_continuation": "她决定继续查证。",
                "choice": "继续查证",
            }
        ],
        decision_history=[],
    )
    game_loop = SimpleNamespace(player_state=player, ai_generator=generator)
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda _game_id, _user_id: SimpleNamespace(game_loop=game_loop),
    )

    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=52), user_id=None)
    )

    assert result["summary_text"]
    assert generator.calls[0]["request_timeout"] <= 30


def test_life_summary_timeout_returns_grounded_fallback_without_mutating_history(
    monkeypatch,
) -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "event_description": "林晓完成了项目调研。",
            "story_continuation": "她决定继续查证。",
            "choice": "继续查证",
        }
    ]
    player = SimpleNamespace(week=0, round_history=history, decision_history=[])
    game_loop = SimpleNamespace(player_state=player, ai_generator=TimedOutSummaryGenerator())
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda _game_id, _user_id: SimpleNamespace(game_loop=game_loop),
    )

    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=52), user_id=None)
    )

    assert result["summary_text"].startswith("第1周：林晓完成了项目调研。\n她决定继续查证。")
    assert player.round_history == history


@pytest.mark.parametrize(
    "provider_summary",
    (
        "第1周，林晓的账户余额达到USD 8,000，存款继续增长。",
        "第1周，林晓的账户余额有所改善，当前财富值也有所提升。",
        "第1周，林晓的存款快要见底。",
    ),
)
def test_rejected_provider_money_state_returns_safe_generated_summary(
    monkeypatch, provider_summary: str
) -> None:
    history = [
        {
            "week": 0,
            "round": 0,
            "event_description": (
                "林晓的账户余额达到USD 8,000，财富并非人生目标，她一直重视家人。"
            ),
            "story_continuation": "她的存款快要见底，但仍面临经济压力，消费也更加谨慎。",
            "choice": "月薪8000，同时陪伴家人",
        }
    ]
    player = SimpleNamespace(week=0, round_history=history, decision_history=[])
    game_loop = SimpleNamespace(
        player_state=player,
        ai_generator=UnsafeSummaryGenerator(provider_summary),
    )
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda _game_id, _user_id: SimpleNamespace(game_loop=game_loop),
    )

    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=52), user_id=None)
    )
    final_summary = result["summary_text"]

    assert not contains_precise_financial_fact(final_summary)
    assert not contains_tracked_wealth_state(final_summary)
    assert "8,000" not in final_summary
    assert "000" not in final_summary
    assert "账户余额" not in final_summary
    assert "存款" not in final_summary
    assert "月薪8000" not in final_summary
    assert "财富并非人生目标" in final_summary
    assert "经济压力" in final_summary


def test_all_history_includes_every_character_before_reduction(monkeypatch) -> None:
    class StageRecorder(RecordingSummaryGenerator):
        def generate_completion(self, **kwargs):
            self.calls.append(kwargs)
            prompt = kwargs["prompt"]
            if "【阶段摘要】" in prompt:
                if "母亲曾藏起录取通知。" in prompt:
                    return "林晓找到了录取通知，终于明白母亲当年的选择。"
                return "林晓调查来信。"
            if "母亲把录取通知书藏在旧皮箱的夹层。" in prompt:
                return "母亲曾藏起录取通知。"
            return "林晓追查旧日来信，在图书馆继续调查。"

    generator = StageRecorder()
    history = [
        {
            "day_index": day,
            "event_description": (
                f"第{day}封信。\n\n"
                + "书架旁下起雨。" * 60
                + ("母亲把录取通知书藏在旧皮箱的夹层。" if day == 336 else f"信件编号{day}。")
                + "书架旁下起雨。" * 60
                + f"落款{day}。"
            ),
            "choice": f"选择{day}。",
        }
        for day in range(672)
    ]
    player = SimpleNamespace(week=95, day_history=history)
    game_loop = SimpleNamespace(player_state=player, ai_generator=generator)
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda _game_id, _user_id: SimpleNamespace(game_loop=game_loop),
    )

    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=None), user_id=None)
    )

    assert (result["start_week"], result["end_week"], result["story_count"]) == (1, 96, 672)
    prompts = [str(call["prompt"]) for call in generator.calls]
    originals = [pr for pr in prompts if "【故事证据】" in pr]
    assert len(originals) > 1
    assert all(len(pr) <= 25_000 for pr in prompts)
    assert len(prompts) == len(originals) + 1
    assert prompts[-1].count("林晓追查旧日来信，在图书馆继续调查。") == len(originals) - 1
    assert prompts[-1].count("母亲曾藏起录取通知。") == 1
    assert "【阶段摘要】" in prompts[-1]
    body = "\n".join(originals)
    for record in history:
        assert body.count(record["event_description"]) == 1
        assert body.count(record["choice"]) == 1
    assert "母亲把录取通知书藏在旧皮箱的夹层。" in body
    assert result["summary_text"] == "林晓找到了录取通知，终于明白母亲当年的选择。"


def test_legacy_story_history_precedes_clipped_decisions_and_keeps_continuations(monkeypatch):
    generator = RecordingSummaryGenerator()
    player = SimpleNamespace(
        week=0,
        story_history=[
            {
                "week": 0,
                "round": 1,
                "story": "事件" * 200 + "失踪的朋友重新出现。",
                "continuation": "她赶去车站。",
            },
        ],
        decision_history=[
            {"week": 0, "round": 0, "event": "她收到了来信。", "choice": "拆信"},
            {"week": 0, "round": 1, "event": "事件" * 100 + "...", "choice": "迎接朋友"},
        ],
    )
    game_loop = SimpleNamespace(player_state=player, ai_generator=generator)
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda *_: SimpleNamespace(game_loop=game_loop),
    )
    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=None), user_id=None)
    )
    assert result["story_count"] == 2
    prompt = generator.calls[0]["prompt"]
    assert "她赶去车站。" in prompt
    assert prompt.index("拆信") < prompt.index("失踪的朋友重新出现。")
    assert prompt.count("迎接朋友") == 1
    assert "事件..." not in prompt


def test_oversize_chapter_uses_every_fragment_and_recursively_combines(monkeypatch):
    class LongSummaryGenerator(RecordingSummaryGenerator):
        def generate_completion(self, **kwargs):
            self.calls.append(kwargs)
            prompt = kwargs["prompt"]
            if "【阶段摘要】" in prompt:
                return "她找到了信件。"
            return "她深入调查来信的来源。" * 70

    generator = LongSummaryGenerator()
    story = "".join(f"第{i}封信。" + "纸" * 975 + "。" for i in range(820))
    choice = "翻开信纸" * 6300 + "并仔细阅读。"
    player = SimpleNamespace(
        week=0,
        day_history=[
            {
                "day_index": 0,
                "event_description": story,
                "choice": choice,
                "transition_text": "天已大亮。",
            }
        ],
    )
    game_loop = SimpleNamespace(player_state=player, ai_generator=generator)
    assert get_game_db().create_game(language="zh", initial_state=vars(player)) == 1
    monkeypatch.setattr(
        _deps.session_service,
        "get_or_restore",
        lambda *_: SimpleNamespace(game_loop=game_loop),
    )
    result = asyncio.run(
        summary.generate_summary(1, GenerateSummaryRequest(weeks=None), user_id=None)
    )
    assert result["story_count"] == 1
    raw = [
        c["prompt"].split("【故事证据】\n")[1].split("\n\n请用第三人称")[0]
        for c in generator.calls
        if "【故事证据】" in c["prompt"]
    ]
    assert all(0 < len(text) <= 24_000 for text in raw)
    assert story in "".join(raw)
    assert choice in "".join(raw)
    assert "天已大亮。" in "".join(raw)
    merges = [c["prompt"] for c in generator.calls if "【阶段摘要】" in c["prompt"]]
    assert len(merges) >= 3
    assert sum(prompt.count("她深入调查来信的来源。" * 70) for prompt in merges) == len(raw)
    assert merges[-1].count("她找到了信件。") == len(merges) - 1
    assert all(len(c["prompt"]) <= 25_000 for c in generator.calls)
