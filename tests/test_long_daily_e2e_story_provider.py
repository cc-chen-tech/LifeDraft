"""Long Chinese daily fixtures must survive the same checks as short chapters."""

import json

import pytest

from src.ai.budgets import measure_narrative_length, resolve_daily_round_budget
from src.ai.e2e_story_provider import deterministic_e2e_response
from src.ai.quick_validator import quick_validate_story
from src.ai.system_prompts import get_system_prompt
from src.game.daily_timeline import build_daily_timeline

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("preference,minimum,maximum", [("listen", 2800, 3200), ("standard", 800, 1400)])
@pytest.mark.parametrize(
    "history",
    [
        "昨日完整故事：{}",
        "第1天已接受故事：{}\n昨日完整故事：见第1天已接受故事全文。",
    ],
    ids=["inline", "history-reference"],
)
def test_long_daily_fixture_advances_with_its_own_choices(
    monkeypatch, preference, minimum, maximum, history
):
    monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "1")
    monkeypatch.setenv("ENABLE_DAILY_LISTENING_LENGTH", "true")

    def chapter(day, prompt):
        state = {
            "timeline": build_daily_timeline(start_date="1187-05-01", day_index=day),
            "daily_chapter_length": preference,
        }
        budget = resolve_daily_round_budget(state, "expert", "zh")
        assert budget.listening == (preference == "listen")
        novelist = "story_chapter" if budget.listening else "story_novelist"
        story = deterministic_e2e_response(
            get_system_prompt(novelist, "zh"), user_prompt=prompt, narrative_budget=budget
        )
        assert story and minimum <= measure_narrative_length(story, "zh") <= maximum
        paragraphs = story.split("\n\n")
        assert len(paragraphs) > 1 and len(set(paragraphs)) == len(paragraphs)
        result = quick_validate_story(
            story,
            character_settings={"era": {"name": "南宋", "period": "古代"}},
            available_people=["李逍遥", "赵灵儿"],
            language="zh",
        )
        assert result.passed, result.issues
        reply = deterministic_e2e_response(get_system_prompt("option_generator", "zh"), user_prompt=story)
        assert reply
        options = json.loads(reply)["options"]
        assert [item["likely_choice"] for item in options] == [True, False, False]
        return story, [item["text"] for item in options]

    first, opening_choices = chapter(0, "请生成今日故事。")
    second, next_choices = chapter(1, history.format(first))
    assert set(first.split("\n\n")).isdisjoint(second.split("\n\n"))
    assert opening_choices == [
        "继续核对尚未确认的线索",
        "先问清事情中的关键疑点",
        "谨慎回应并保留查证余地",
    ]
    assert next_choices == [
        "先记下两处刻痕的位置",
        "到转角查看另一块石头",
        "留在树下等人印证",
    ]


def test_real_chapter_prompt_stays_opt_in_and_english_uses_the_existing_fixture(monkeypatch):
    monkeypatch.setenv("ENABLE_DAILY_LISTENING_LENGTH", "true")
    state = {
        "timeline": build_daily_timeline(start_date="2001-06-08", day_index=0),
        "daily_chapter_length": "listen",
    }
    monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
    zh = resolve_daily_round_budget(state, "expert", "zh")
    assert deterministic_e2e_response(get_system_prompt("story_chapter", "zh"), narrative_budget=zh) is None
    monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "1")
    en = resolve_daily_round_budget(state, "expert", "en")
    assert not en.listening
    story = deterministic_e2e_response(get_system_prompt("story_novelist", "en"), narrative_budget=en)
    assert story and story.startswith("In the morning meeting room")
