"""First-day length guidance at the real SDK boundary with a loopback provider."""

import json

import pytest

from config.feature_flags import FEATURE_DEFAULTS, set_feature
from config.prompts.story_prompts import get_round_event_prompt
from src.ai.budgets import length_correction, resolve_narrative_budget
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit

_FLAG = "compact_daily_opening_prompt"
_STORY = (
    "林岚想保住书店，却没钱续租。\n\n"
    "早上她在柜台翻开账本，逐笔核对租金。门外传来敲门声，房东已经到了。"
    "她看着还没填好的支票，迟迟没有落笔。"
)
_REVIEW = json.dumps({"issues": [], "should_retry": False})
_OPTIONS = json.dumps({"options": [
    {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
    for i, text in enumerate(("商谈延期交租", "再核对账本", "让房东先进门"))
]}, ensure_ascii=False)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
def test_master_first_day_prompt_and_actual_length_limit(enabled, overflow):
    budget = resolve_narrative_budget("round", "generate", "master", "zh")
    low, high = budget.length.target_min, budget.length.target_max
    overlong = _STORY + "她把旧账上的数字一笔笔抄到了纸上。" * 130
    correction = length_correction(overlong, budget)
    assert correction
    responses = ([overlong] if overflow else []) + [_STORY, _REVIEW, _OPTIONS]
    with round_settings(), round_transport(*responses, day=0, quality="master") as session:
        generate, args, tracker, requests, chunks = session
        set_feature(_FLAG, enabled)
        event = generate(**args)
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1 + overflow, 1, 1)
    assert len(requests) == len(responses)
    assert event.event_description == _STORY
    assert "".join(chunks) == _STORY
    assert tracker.budget == budget
    assert requests[0]["max_tokens"] == budget.max_output_tokens
    prompt = requests[0]["messages"][-1]["content"]
    if enabled:
        assert f"按约{low}字的短篇构思" in prompt
        assert prompt.count(f"{high}字") == 1
        assert f"绝不超过{high}字" in prompt
        assert f"{low}-{high}字" not in prompt
    else:
        assert f"{low}-{high}字" in prompt
    if overflow:
        assert correction in requests[1]["messages"][-1]["content"]


def test_no_player_prompt_changes_by_default():
    assert FEATURE_DEFAULTS[_FLAG] is False


@pytest.mark.parametrize(("language", "level", "day"), [
    ("zh", "master", 1), ("zh", "master", None),
    ("zh", "fast", 0), ("zh", "expert", 0), ("en", "master", 0),
])
def test_other_prompts_remain_identical(language, level, day):
    state = {"player_name": "林岚" if language == "zh" else "Mara", "week": 0, "age": 28}
    if day is not None:
        state["timeline"] = build_daily_timeline(start_date="2026-08-12", day_index=day)
    with round_settings():
        def render(enabled):
            set_feature(_FLAG, enabled)
            return get_round_event_prompt(state, language, 0, "", {}, quality_level=level)

        assert render(False) == render(True)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_repeated_overflow_only_measures_the_attached_draft(language, quality, caplog):
    from src.ai.budgets import measure_narrative_length
    from src.observability.diagnostics import diagnostic_context

    if language == "zh":
        story, options = _STORY, _OPTIONS
        lines = ("窗外的雨声渐渐响了。", "门前的行人停下脚步。", "林岚翻开了旧账本。")
        measurement, orphan = "上一稿实测", "把草稿当作情节提纲"
    else:
        story = (
            "Mara saw the rent notice on the shop door. She checked the lease and found a date in red. "
            "The owner waited outside while she counted the coins on the counter."
        )
        options = json.dumps({"options": [
            {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
            for i, text in enumerate(("Check the lease", "Speak to the owner", "Open the shop"))
        ]})
        lines = ("Rain tapped the glass. ", "She took a long breath. ", "The door swung open. ")
        measurement, orphan = "The draft contains", "Use the draft only as plot notes"
    drafts = [(story + ("" if language == "zh" else " ") + line * 360).strip() for line in lines]
    parts = [drafts[0], story, options] if quality == "fast" else [*drafts, story, _REVIEW, options]
    with round_settings(), round_transport(*parts, day=0, quality=quality, language=language) as session:
        generate, args, tracker, requests, chunks = session
        with diagnostic_context(feature="release_model_smoke"), caplog.at_level("INFO", logger="diagnostic"):
            event = generate(**args)

    rows = [r.event_data for r in caplog.records if r.name == "diagnostic" and r.msg == "story_candidate"]
    passed = [row for row in rows if row["outcome"] == "passed"]
    assert len(passed) == tracker.prose_calls
    assert [(r["attempt"], r.get("count")) for r in passed] == [
        (i, measure_narrative_length(text, language))
        for i, text in enumerate(parts[:tracker.prose_calls], 1)
    ]
    assert all("count" not in r for r in rows if r["outcome"] != "passed")
    assert not any(text in json.dumps(rows, ensure_ascii=False) for text in drafts + [story])
    assert event.event_description == story and chunks == [story]
    assert len(requests) == tracker.total_calls == len(parts)
    assert tracker.prose_calls == (2 if quality == "fast" else 4)
    prompts = [request["messages"][-1]["content"] for request in requests[:tracker.prose_calls]]
    for i in range(1, len(prompts), 2):
        correction = length_correction(drafts[i - 1], tracker.budget)
        assert correction and correction in prompts[i]
        assert drafts[i - 1] in prompts[i]
        assert prompts[i].count(measurement) == 1
    if quality != "fast":
        assert all(draft not in prompts[2] for draft in drafts)
        assert measurement not in prompts[2] and orphan not in prompts[2]
        assert "[Retry Hint]" in prompts[2]
        assert "[Retry Hint]" not in prompts[3]


@pytest.mark.parametrize("source", ["shape", "repeat", "consistency", "empty"])
def test_length_restart_does_not_leak_into_quick_repair(source):
    overlong = _STORY + "她又核对了一遍租金。" * 230
    previous = _STORY + "林岚向门外望去。" * 15
    conflict = json.dumps({"should_retry": True, "issues": [{
        "dimension": "geographic", "severity": "CRITICAL",
        "description": "角色跨城瞬移", "fix_suggestion": "补充行程",
    }]})
    rejected = "这个故事才刚刚开始。" + _STORY
    prior = {
        "shape": [overlong, overlong],
        "repeat": [previous, overlong],
        "consistency": [previous, conflict, overlong],
        "empty": [overlong, overlong, ""],
    }[source]
    with round_settings(), round_transport(
        *prior, rejected, _STORY, _REVIEW, _OPTIONS, day=0, quality="master"
    ) as session:
        generate, args, tracker, requests, chunks = session
        if source == "repeat":
            args["character_settings"]["opening_story"] = previous
        event = generate(**args)

    assert event.event_description == _STORY and chunks == [_STORY]
    assert tracker.prose_calls == 4 + (source == "empty") and tracker.option_calls == 1
    assert len(requests) == tracker.total_calls == len(prior) + 4
    fresh = requests[2 + (source == "consistency")]["messages"][-1]["content"]
    quick = requests[-3]["messages"][-1]["content"]
    assert "[Retry Hint]" in fresh and overlong not in fresh
    assert "上一稿实测" not in fresh and "把草稿当作情节提纲" not in fresh
    assert rejected in quick and "【定点修订" in quick
    assert "[Retry Hint]" not in quick and "上一稿实测" not in quick
