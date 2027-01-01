"""Loopback-only service regression matrix. Uses the existing repository HTTP fixture."""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import CancelledError
from pathlib import Path

import pytest

from src.ai.cache import EventCache
from src.ai.generator import EventGenerator
from src.ai.story_exceptions import StoryContinuationFailure, StoryGenerationFailure
from src.game.daily_timeline import build_daily_timeline, is_daily_timeline
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from src.game.story_service import StoryService
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint

pytestmark = pytest.mark.integration
STORY = (
    "于谦推开北城门的木窗，重新展开那幅旧舆图。云层压得很低，巷口响起急促的脚步声。"
    "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
    "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
)
OPTIONS = {
    "options": [
        {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "持剑下楼查看", "effects": {"energy": -1}},
        {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
    ]
}


@pytest.fixture(autouse=True)
def legacy_settings():
    values = {"ENABLE_SOFT_NARRATIVE_LENGTHS": "true", "ENABLE_UNIFIED_NARRATIVE_BUDGETS": "false"}
    prior = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def setup_story(endpoint: Endpoint, quality: str, daily: bool = True):
    # Select the requested format directly. Loading an old saved dictionary
    # can silently promote the weekly case when daily migration is enabled.
    state = PlayerState(
        player_name="于谦", week=5, age=25,
        character_settings={"name": "于谦", "era": {"year": 1421}, "age": {"age": 25}},
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    assert is_daily_timeline(state.to_dict()) is daily
    gen = EventGenerator(api_key="test-only", quality_level=quality, use_cache=False)
    gen.ai_client.require_openai_client().close()
    gen.ai_client.client = endpoint.client.require_openai_client()
    return gen, state


def run_story(gen, state, surface, streamed=None):
    args = {
        "language": "en" if surface == "english" else "zh",
        "character_settings": state.character_settings,
    }
    if surface == "legacy":
        return gen.generate_event(state.to_dict(), stream_callback=streamed, **args)
    if surface == "custom":
        return StoryService(gen, "zh").generate_custom_choice_result(
            "于谦又回到城楼。",
            "去见知府。",
            current_state=state.to_dict(),
            character_settings=state.character_settings,
        )
    if surface == "scheduled":
        return RoundEventGenerator(
            lambda: state, gen, lambda: "zh", None, None, None
        )._generate_scheduled_event([{"description": "查看城防", "parties": ["于谦"]}], state)
    return gen.generate_round_event(
        state.to_dict(), round_number=1, round_context="", stream_callback=streamed, **args
    )


@pytest.mark.parametrize(
    "surface,quality",
    [
        ("daily", "fast"),
        ("daily", "expert"),
        ("daily", "master"),
        ("weekly", "expert"),
        ("english", "expert"),
        ("legacy", "expert"),
        ("custom", "expert"),
        ("scheduled", "expert"),
    ],
)
@pytest.mark.parametrize(
    "reply,expected",
    [
        pytest.param(Reply(400, "non-public-test"), 1, id="permanent"),
        pytest.param(
            Reply(400, "Invalid max_tokens value", should_retry="false"), 1, id="reduction-opt-out"
        ),
        pytest.param(Reply(401, "non-public-test"), 1, id="unauthorized"),
        pytest.param(Reply(429, "non-public-test", should_retry="false"), 1, id="opt-out"),
        pytest.param(Reply(503, "non-public-test", should_retry="false"), 1, id="outage-opt-out"),
        pytest.param(Reply(429, "non-public-test", retry_ms=90000), 1, id="lengthy-backoff"),
        pytest.param(Reply(429, "non-public-test", retry_ms=3), 3, id="transport-exhausted"),
    ],
)
def test_stop_after_transport_finishes(
    endpoint: Endpoint, surface: str, quality: str, reply: Reply, expected: int
):
    """Transport errors cannot be improved by asking the writer to rewrite."""
    endpoint.replies.extend([reply] * 16)
    gen, state = setup_story(endpoint, quality, surface not in ("weekly", "legacy"))
    visible = []
    app_error = {"legacy": ValueError, "custom": StoryContinuationFailure}.get(
        surface, StoryGenerationFailure
    )
    with pytest.raises(app_error) as exc:
        run_story(gen, state, surface, visible.append)
    limit = min(2, expected) if quality == "fast" else expected
    sent = len(endpoint.requests)
    assert sent == limit
    assert len([e for e in endpoint.events if e["phase"] == "provider"]) == limit
    assert not visible
    assert "non-public-test" not in str(exc.value) + json.dumps(endpoint.events + endpoint.requests)


@pytest.mark.parametrize(
    "case", ["clean", "transient", "blank", "cut", "options", "options-refused"]
)
def test_keep_text_and_option_retries_distinct(endpoint: Endpoint, case: str):
    gen, state = setup_story(endpoint, "expert")
    replies = {
        "clean": [Reply(text=STORY)],
        "transient": [Reply(503), Reply(text=STORY)],
        "blank": [Reply(text=""), Reply(text=STORY)],
        "cut": [Reply(text=STORY[:-8], finish="length"), Reply(text=STORY[-8:])],
        "options": [Reply(text=STORY), Reply(text='{"options":[]}')],
        "options-refused": [Reply(text=STORY), Reply(400)],
    }[case]
    replies.insert(1 if case.startswith("options") else len(replies), Reply(text='{"issues":[]}'))
    if case != "options-refused":
        replies.append(Reply(text=json.dumps(OPTIONS)))
    endpoint.replies.extend(replies)
    visible = []
    event = run_story(gen, state, "daily", visible.append)
    assert event.event_description == "".join(visible) == STORY
    assert len(event.options) == 3
    assert len(endpoint.requests) == len(replies)
    provider = [e for e in endpoint.events if e["phase"] == "provider"]
    assert len(provider) == len(endpoint.requests)
    if case != "options-refused":
        assert [o.text for o in event.options] == [o["text"] for o in OPTIONS["options"]]


@pytest.mark.parametrize("surface", ["daily", "weekly"])
@pytest.mark.parametrize("length", [1000, 1329, 1401])
def test_option_refusal_keeps_the_selected_prose(
    endpoint: Endpoint, surface: str, length: int
) -> None:
    from tests.test_soft_narrative_length_recovery import _story_with_length

    gen, state = setup_story(endpoint, "expert", daily=surface == "daily")
    state.player_name = "林岚"
    state.character_settings = {"name": "林岚", "era": {"year": 2026}}
    if surface == "daily":
        state.timeline = build_daily_timeline(start_date="2026-04-10", day_index=1)
    initial = _story_with_length(length)
    revised = _story_with_length(900).replace("林岚", "周宁", 1)
    needs_repair = surface == "daily" and length > 1400
    accepted = revised if needs_repair else initial
    replies = [Reply(text=initial)]
    if needs_repair:
        replies.append(Reply(text=revised))
    categories = ["prose"] * len(replies)
    if surface == "daily":
        replies.append(Reply(text='{"issues":[]}'))
        categories.append("validation")
    replies.append(Reply(429, should_retry="false"))
    categories.append("option")
    endpoint.replies.extend(replies)
    visible = []
    event = run_story(gen, state, surface, visible.append)
    assert visible == [accepted] == [event.event_description]
    assert len(event.options) == 3
    assert len(endpoint.requests) == len(replies)
    assert [e["budget_category"] for e in endpoint.events] == categories
    assert not endpoint.replies
    assert accepted[:28] in json.dumps(endpoint.requests[-1]["messages"], ensure_ascii=False)


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("before, after", [(1000, 900), (1329, 900), (900, 1329)])
def test_latest_qualified_draft_survives_a_later_option_refusal(
    endpoint: Endpoint, daily: bool, before: int, after: int
) -> None:
    from tests.test_soft_narrative_length_recovery import _story_with_length

    gen, state = setup_story(endpoint, "expert", daily=daily)
    state.player_name = "林岚"
    state.character_settings = {"name": "林岚", "era": {"year": 2026}}
    if daily:
        state.timeline = build_daily_timeline(start_date="2026-04-10", day_index=1)
    initial = _story_with_length(before)
    revised = _story_with_length(after).replace("林岚", "周宁", 1)
    # Both drafts are valid. The first option set has an out-of-range effect.
    options = [
        {"text": "细读合作条款", "likely_choice": True, "effects": {"mood": 50}},
        {"text": "请伙伴一起把关", "effects": {"energy": 2}},
        {"text": "先锁定关键风险", "effects": {"knowledge": 1}},
    ]
    checks = [Reply(text='{"issues":[]}')] if daily else []
    endpoint.replies.extend([
        Reply(text=initial), *checks, Reply(text=json.dumps({"options": options})),
        Reply(text=revised), *checks, Reply(429, should_retry="false"),
    ])
    visible = []
    event = run_story(gen, state, "daily" if daily else "weekly", visible.append)
    assert visible == [revised] == [event.event_description]
    assert len(event.options) == 3
    cycle = ["prose", "validation", "option"] if daily else ["prose", "option"]
    assert [e["budget_category"] for e in endpoint.events] == cycle * 2
    for pos, draft in [(len(cycle) - 1, initial), (-1, revised)]:
        assert draft[:28] in json.dumps(endpoint.requests[pos]["messages"], ensure_ascii=False)


def test_do_not_undo_reduced_max_tokens_400(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "master", False)
    endpoint.replies.extend(
        [Reply(400, "Invalid max_tokens value"), Reply(text=STORY), Reply(text=json.dumps(OPTIONS))]
    )
    event = run_story(gen, state, "legacy")
    assert event.event_description == STORY
    assert [r["max_tokens"] for r in endpoint.requests[:2]] == [8192, 8000]
    assert len(endpoint.requests) == 3


def test_keep_custom_invalid_json_retry(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend(
        [Reply(text="incomplete"), Reply(text=json.dumps({"story_continuation": STORY}))]
    )
    result = run_story(gen, state, "custom")
    assert result["story_continuation"] == STORY
    assert len(endpoint.requests) == 2


def test_do_not_publish_after_exhausted_review(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend([Reply(text=STORY), Reply(503), Reply(503), Reply(text=STORY)])
    visible = []
    with pytest.raises(StoryGenerationFailure):
        run_story(gen, state, "daily", visible.append)
    assert not visible
    assert [e["budget_category"] for e in endpoint.events] == ["prose", "validation", "validation"]


def test_keep_explicit_attempt_limit_after_reduction(endpoint: Endpoint):
    endpoint.replies.extend([Reply(400, "Invalid max_tokens value"), Reply(text=STORY)])
    with pytest.raises(ValueError):
        endpoint.client.call_with_retry("system", "user", retry_count=1, max_tokens=8192)
    assert [r["max_tokens"] for r in endpoint.requests] == [8192]


def test_preserve_timeout_fence_for_long_delay(endpoint: Endpoint):
    from src.ai.budgets import GenerationDeadlineExceeded
    from tests.test_provider_attempts import tracker_for

    tracker = tracker_for(total_deadline_seconds=0.15)
    endpoint.replies.extend([Reply(429, retry_ms=500), Reply(text=STORY)])
    with pytest.raises(GenerationDeadlineExceeded):
        endpoint.client.call("system", "user", generation_tracker=tracker)
    assert len(endpoint.requests) == tracker.total_calls == 1


def test_weekly_scheduled_keeps_compatibility_fallback(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert", False)
    endpoint.replies.append(Reply(400, "non-public-test"))
    event = run_story(gen, state, "scheduled")
    assert event is not None and event.event_description and len(event.options) == 3
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("case", ["refused", "rate_limited", "invalid", "success"])
def test_effect_retries_stop_on_transport_errors_but_keep_content_repair(
    endpoint: Endpoint, case: str, language: str
):
    gen, state = setup_story(endpoint, "expert")
    valid = {"energy": 1, "mood": -1, "knowledge": 2}
    complete = Reply(text=json.dumps(valid))
    failed = {
        "refused": Reply(400, "not-for-user"),
        "rate_limited": Reply(429, "not-for-user", should_retry="false"),
        "invalid": Reply(text='{"energy": true}'),
        "success": complete,
    }
    endpoint.replies.extend([failed[case], complete])
    service = StoryService(gen, language)
    args = (
        ("城门开了。", "登上城楼。")
        if language == "zh"
        else ("The gate opened.", "Climb the tower.")
    )
    if case in ("invalid", "success"):
        assert service.generate_custom_choice_effects(*args) == valid
    else:
        with pytest.raises(StoryContinuationFailure) as exc:
            service.generate_custom_choice_effects(*args)
        assert "not-for-user" not in str(exc.value)
    assert len(endpoint.requests) == (2 if case == "invalid" else 1)
    assert len([e for e in endpoint.events if e["phase"] == "provider"]) == len(endpoint.requests)


@pytest.mark.parametrize("surface", ["legacy", "daily"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError,
        ValueError,
        RuntimeError,
        BrokenPipeError,
        StopIteration,
        pytest.param(CancelledError, id="worker-cancelled"),
        pytest.param(asyncio.CancelledError, id="async-cancelled"),
    ],
)
def test_delivery_failure_cannot_reopen_story_or_option_selection(
    endpoint: Endpoint,
    tmp_path: Path,
    surface: str,
    error: type[BaseException],
) -> None:
    gen, state = setup_story(endpoint, "expert", daily=surface == "daily")
    if surface == "legacy":
        gen.cache = EventCache(cache_dir=tmp_path)
    # A working second draft makes an accidental retry observable, even if
    # the recipient would accept a second notification.
    for text in (STORY, STORY.replace("旧舆图", "新舆图")):
        endpoint.replies.append(Reply(text=text))
        if surface == "daily":
            endpoint.replies.append(Reply(text='{"issues":[]}'))
        endpoint.replies.append(Reply(text=json.dumps(OPTIONS)))
    expected_calls = 3 if surface == "daily" else 2
    visible = []
    failure = error("subscriber stopped")

    def receive(text: str) -> None:
        visible.append((text, len(endpoint.requests)))
        if len(visible) == 1:
            raise failure

    with pytest.raises(error) as raised:
        run_story(gen, state, surface, receive)
    assert raised.value is failure
    assert visible == [(STORY, expected_calls)]
    assert len(endpoint.requests) == expected_calls
    if gen.cache is not None:
        assert gen.cache.get(state.to_dict(), "zh") is None


def test_legacy_cache_contains_the_event_delivered_with_its_original_options(
    endpoint: Endpoint,
    tmp_path: Path,
) -> None:
    gen, state = setup_story(endpoint, "expert", daily=False)
    gen.cache = EventCache(cache_dir=tmp_path)
    endpoint.replies.extend([Reply(text=STORY), Reply(text=json.dumps(OPTIONS))])
    visible = []
    event = run_story(gen, state, "legacy", visible.append)
    assert visible == [event.event_description] == [STORY]
    assert [option.text for option in event.options] == [
        option["text"] for option in OPTIONS["options"]
    ]
    assert sum(option.likely_choice for option in event.options) == 1
    cached = gen.cache.get(state.to_dict(), "zh")
    assert cached is not None and cached.event_description == event.event_description
    assert [(option.text, option.effects) for option in cached.options] == [
        (option.text, option.effects) for option in event.options
    ]
    assert len(endpoint.requests) == 2


def test_delivery_timeout_after_local_options_cannot_reselect_the_story(endpoint: Endpoint) -> None:
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend([Reply(text=STORY), Reply(text='{"issues":[]}'), Reply(400)])
    visible = []
    failure = TimeoutError("reader disconnected")

    def receive(text: str) -> None:
        visible.append(text)
        raise failure

    with pytest.raises(TimeoutError) as raised:
        run_story(gen, state, "daily", receive)
    assert raised.value is failure
    assert visible == [STORY]
    assert len(endpoint.requests) == 3


@pytest.mark.parametrize("surface", ["daily", "english", "weekly", "legacy"])
@pytest.mark.parametrize("case", ["fragment", "repaired", "short-first"])
def test_a_whole_draft_retry_must_not_publish_an_excerpt(
    endpoint: Endpoint, tmp_path: Path, surface: str, case: str
) -> None:
    gen, state = setup_story(endpoint, "expert", daily=surface in ("daily", "english"))
    assert gen.story_gen._soft_narrative_lengths
    if surface == "legacy":
        gen.cache = EventCache(cache_dir=tmp_path)
    english = surface == "english"
    if english:
        prompt = "Click End Turn to continue. "
        fragment = "The wind stopped."
        scene = (
            "Lin unfolded a map in the narrow room above the gate. The ink was still wet. "
            "A courier arrived, carrying a letter from the western pass. He pointed to the "
            "crossing where the bridge had stood before the floods. Lin turned the letter "
            "over and found a second route in pencil along the margin. "
        )
        actions = ["Check the map", "Question the courier", "Visit the crossing"]
    else:
        prompt = "任务完成，情绪值+10，风停了。"
        fragment = "风停了。"
        scene = STORY
        actions = [row["text"] for row in OPTIONS["options"]]
    body = "\n\n".join(scene.strip() for _ in range(5))
    original = body.replace("\n\n", "\n\n" + prompt, 1)
    choices = [dict(option, text=label) for option, label in zip(OPTIONS["options"], actions)]
    replies = [Reply(text=fragment if case == "short-first" else original)]
    if case != "short-first":
        replies.append(Reply(text=body if case == "repaired" else fragment))
    if surface != "legacy":
        replies.append(Reply(text='{"issues":[]}'))
    replies.append(Reply(text=json.dumps({"options": choices})))
    endpoint.replies.extend(replies)
    chunks = []
    if case == "fragment":
        with pytest.raises(ValueError if surface == "legacy" else StoryGenerationFailure):
            run_story(gen, state, surface, chunks.append)
        assert not chunks
        if gen.cache:
            assert gen.cache.get(state.to_dict(), "zh") is None
    else:
        event = run_story(gen, state, surface, chunks.append)
        assert chunks == [fragment if case == "short-first" else body]
        assert event.event_description == chunks[0]
        assert len(endpoint.requests) == len(replies)


@pytest.mark.parametrize("scene_type", ["unpunctuated", "ellipsis", "minimal", "deduplicate"])
@pytest.mark.parametrize("english", [False, True])
def test_whole_story_comparison_ignores_punctuation_and_duplicate_paragraphs(
    endpoint: Endpoint, scene_type: str, english: bool
) -> None:
    gen, state = setup_story(endpoint, "expert")
    lang = "english" if english else "daily"
    paragraph = (
        "A courier arrived with a map of the old roads. Lin held the paper up to the light "
        "and saw another line in faded pencil. The bridge was gone. He called the courier "
        "back and sent a note to the guards at the crossing."
        if english
        else "于谦走到窗前，借着暮色辨认图上的字迹。风从城墙的缺口吹来，手中的舆图微微颤动。"
        "他发现木桥早已冲断，连忙叫住正要离开的信使，托他给渡口的守卫捎个口信。"
    )
    fragment = "The wind stopped." if english else "风停了。"
    if scene_type == "deduplicate":
        # Keeping every distinct paragraph can be a large, legitimate reduction.
        initial = "\n\n".join([paragraph] * 24)
    else:
        sep = "…" if scene_type == "ellipsis" else (";" if english else "；")
        initial = "\n\n".join(
            f"{i} {paragraph.replace('.', sep).replace('。', sep)}" for i in range(24)
        )
        if scene_type == "minimal":
            initial += "." if english else "。"
    revised = paragraph if scene_type == "deduplicate" else fragment
    endpoint.replies.extend(
        [
            Reply(text=initial),
            Reply(text=revised),
            Reply(text='{"issues":[]}'),
            Reply(text=json.dumps(OPTIONS)),
        ]
    )
    chunks = []
    if scene_type == "deduplicate":
        event = run_story(gen, state, lang, chunks.append)
        assert chunks == [event.event_description] == [paragraph]
    else:
        with pytest.raises(StoryGenerationFailure):
            run_story(gen, state, lang, chunks.append)
        assert chunks == []
        assert len(endpoint.requests) == 2


@pytest.mark.parametrize("quality", ["expert", "master"])
def test_a_fragment_after_consistency_review_is_not_a_failed_review(endpoint: Endpoint, quality):
    from src.ai.story_exceptions import GenerationFailureCode

    gen, state = setup_story(endpoint, quality)
    conflict = {
        "should_retry": True,
        "issues": [
            {
                "dimension": "identity",
                "severity": "CRITICAL",
                "description": "inconsistent protagonist",
                "evidence": "synthetic contradiction",
                "fix_suggestion": "keep the protagonist",
            }
        ],
    }
    endpoint.replies.extend(
        [Reply(text=STORY), Reply(text=json.dumps(conflict)), Reply(text="风停了。")]
    )
    chunks = []
    with pytest.raises(StoryGenerationFailure) as failed:
        run_story(gen, state, "daily", chunks.append)
    assert len(endpoint.requests) == 3 and not chunks
    assert failed.value.failure_code is GenerationFailureCode.INVALID_STORY_STRUCTURE
    assert failed.value.attempts_used == 2


# Same events in each locale. Ten different scenes distinguish an excerpt from deduplication.
_RECEIPT_ZH = (
    "林岚推开木窗，风把清晨的雨吹进了桌边。她收好摊开的账册，先把窗台上那盆刚发芽的薄荷挪进屋里。枝叶间夹着一张潮湿的收据，她认出右下角那枚模糊的印章，正是街对面糕饼店的标记。",
    "昨晚店里的账目差了一笔，小票上的数字恰好等于那笔欠款。她没有立即把钱记进账本，只拿起铅笔，在原先那行字旁边轻轻画了个圈。账房里还没有人来，雨水顺着屋檐一滴滴落在石阶上。",
    "楼下传来铁门拉开的声音。她把小票裹在手帕里，提着伞下楼。隔壁摊贩正忙着把蔬菜从雨棚外搬进来，一捆青葱滚到她脚边。她弯腰帮忙捡起，顺手给木架下垫了块平整的砖。",
    "糕饼店才刚开门，窗边那排玻璃柜还空着。她出示了收据，问能不能核对昨天的账目。柜台后的店员仔细辨认了日期，摇了摇头，说这并不是收款的小票，而是退货时交给顾客的凭据。",
    "她想起昨天傍晚送去的那盒点心，回来时连纸盒都已压扁。负责送货的伙计说是路上摔了一跤，她只让他早点回家休息，没想到竟还牵扯着一笔退货。她把手里的伞靠在门边，抽出随身的记事簿。",
    "店员翻出一本厚册子，按日期找到了那笔单据。收货栏里写的却是另一家铺子的门牌，只有签名处空着。林岚抬头看了一眼墙上的旧地图，发现那家店和自己的店恰好分别在巷口的两头。",
    "她没有急着追问责任，先请求借看原来的订货单。两张纸叠在灯下，墨水留下的痕迹清晰可辨。原单上写的是南门，复写纸上只剩一个门字，旁边的方位被一道折痕截断，难怪会有人看错。",
    "灶间端出第一炉酥饼，空气里浮起一股烤芝麻的香味。她接过店员递来的热茶，算了算从巷南走到巷北的时间。如果送货的人先去了错的地方，再折回来，正好赶上昨天傍晚的那场急雨。",
    "回到街口，她看见昨天的伙计正蹲在檐下整理绳索。她没有提那盒被压扁的点心，只问他还记不记得绕过哪一道门。伙计指了指不远处的蓝色门帘，那里是新开的裁缝铺，门外摆着一排竹椅。",
    "林岚顺着窄巷走到蓝帘前，敲了敲门框。屋里的人听完来意，从抽屉深处拿出了一张旧包装纸。纸角印着糕饼店的标记，展开后还能看到一行字迹，说明这盒东西本该送到一场小小的家宴上。",
)
_RECEIPT_EN = (
    "Lin opened the wooden shutters just as a gust of rain swept across the desk. She rescued a small pot of mint from the sill. Wedged between its saucer and the rough wood was a damp receipt. The faded stamp in the corner belonged to the bakery across the street.",
    "The amount matched the missing sum in the shop ledger. She drew a faint circle around the entry instead of crossing it out. The ink on the receipt would run if she touched it again, so she slid it between the pages of a notebook and reached for her umbrella.",
    "Downstairs, a stall holder was rescuing a stack of vegetables from a leaking canopy. She picked up a bundle of onions that had rolled against her boot. A flat brick beneath one leg of the stand restored its balance, and she continued along the narrow pavement toward the bakery door.",
    "The glass cases were empty. Behind the counter the baker was setting a tray of warm biscuits on a rack. He examined the receipt through a pair of thick spectacles and explained that it recorded a return. Somebody had brought a damaged box back just before the shop closed.",
    "She remembered the crushed parcel that had come back the previous evening. The boy who delivered it had stumbled on a wet step, and she had sent him home to rest. Now she wanted to know exactly where he had gone before the rain began and who had received the parcel.",
    "A heavy book appeared from beneath the counter. The baker traced a row of figures until his finger reached a pencilled address. The number belonged to a shop at the far end of the lane. A narrow blank space remained where the recipient should have signed for the delivery.",
    "Lin asked to see the original order. Under the lamp near her she could make out a crease across the thin sheet. The direction of the gate had disappeared into that fold when the clerk made a copy. Both shops used similar doors, and the number alone would have been little help.",
    "The kitchen smelled of hot sesame seeds. She accepted a cup of tea and counted the minutes it would take to walk between the two gates. A detour through the lane would explain why the boy was still outdoors when the storm started and why he had come back so late.",
    "Outside, the delivery boy was coiling rope beneath an awning. She asked which door he remembered. He pointed toward a blue curtain farther down the lane. A row of bamboo chairs stood outside the tailor shop, exactly where an old street sign directed visitors to the southern entrance.",
    "She knocked on the wooden frame. After listening to her account the tailor found a sheet of wrapping paper in a drawer. The bakery stamp was almost invisible, but the address was clear. The parcel was meant for a small family supper at a house beyond the newly repaired bridge.",
)


@pytest.mark.parametrize(
    "case",
    [
        "excerpt", "padded", "full-padding", "mixed-padding", "repeated-source", "lossless", "concise",
        "numbered-fragment", "numbered-dedup", "heading-dedup", "inline-dedup",
    ],
)
@pytest.mark.parametrize("english", [False, True])
def test_a_short_scene_is_evaluated_against_the_actual_request(endpoint: Endpoint, case, english):
    gen, state = setup_story(endpoint, "expert")
    lang = "english" if english else "daily"
    prompt = "Click End Turn to continue. " if english else "任务完成，情绪值+10，"
    tiny = "The wind stopped." if english else "风停了。"
    if english:
        scene = (
            "Lin examined the map under the lantern. The ink was barely dry. He looked "
            "through the wooden shutters and saw the last ferry leave the distant bank. "
            "Before the storm returned, he packed the map in oilcloth and asked the courier "
            "to ride ahead to the crossing."
        )
        short = "Lin picked up the map and saw that the bridge had vanished. He called the courier back."
        concise = (
            "The bridge was gone. Lin studied the map and marked the crossing in pencil. "
            "A line of heavy clouds had already gathered over the river. Lin wrapped the "
            "map carefully and sent a note to the guards on the far bank."
        )
    else:
        scene = (
            "于谦走到窗前，借着暮色辨认图上的字迹。风从城墙的缺口吹来，手中的舆图微微颤动。"
            "他发现木桥早已冲断，连忙叫住正要离开的信使，托他给渡口的守卫捎个口信。"
        )
        short = "于谦抬手扶住舆图，才看清水里的桥墩。他急忙拦下了信使。"
        concise = (
            "旧图标出的木桥已在雨中坍塌，行人只能绕路。于谦追到城门，"
            "叫住信使，把改好的路线交给他，叮嘱他在天黑之前赶到渡口。"
        )
    sep = " " if english else ""
    scenes = _RECEIPT_EN if english else _RECEIPT_ZH
    original = "\n\n".join([*scenes, prompt + tiny])
    replacement = scenes[0]
    if case == "padded":
        replacement = sep.join([tiny] * 32)
    elif case == "full-padding":
        replacement = sep.join([tiny] * (95 if english else 125))
    elif case == "mixed-padding":
        replacement = sep.join([tiny] * 26 + ["Night fell." if english else "入夜了。"])
    elif case == "numbered-fragment":
        replacement = "\n".join(f"{i}. {tiny}" for i in range(1, 41))
    elif case == "inline-dedup":
        short = (
            "Once the rain stopped, Lin took the bus home."
            if english else "等到雨停，林岚坐上了回家的末班车。"
        )
        original = prompt + "\n".join(f"{i}. {short}" for i in range(1, 47))
        replacement = short
    elif case in ("numbered-dedup", "heading-dedup"):
        # Numbering is formatting. Removing it preserves the whole scene.
        marker = "{}. " if case == "numbered-dedup" else "### {}\n"
        original = "\n\n".join(marker.format(i) + short for i in range(1, 65))
        replacement = short
    elif case == "repeated-source":
        original = "\n\n".join([short] * 64)
        replacement = tiny
    elif case == "lossless":
        original = sep.join([scene] * 24)
        replacement = scene
    elif case == "concise":
        original = "\n\n".join([scene, prompt + tiny] + [f"{i} {scene}" for i in range(1, 11)])
        replacement = concise
    endpoint.replies.extend(
        [
            Reply(text=original),
            Reply(text=replacement),
            Reply(text='{"issues":[]}'),
            Reply(text=json.dumps(OPTIONS)),
        ]
    )
    chunks = []
    if case in ("lossless", "concise", "numbered-dedup", "heading-dedup", "inline-dedup"):
        event = run_story(gen, state, lang, chunks.append)
        assert [event.event_description] == chunks == [replacement]
    else:
        with pytest.raises(StoryGenerationFailure):
            run_story(gen, state, lang, chunks.append)
        assert len(endpoint.requests) == 2 and not chunks


@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("action", ["remove-instruction", "keep-one", "dedup"])
@pytest.mark.parametrize("records", ["ledger", "calendar", "years", "price", "ticket"])
def test_numeric_facts_are_part_of_the_story(endpoint: Endpoint, action, english, records):
    gen, state = setup_story(endpoint, "expert")
    if english:
        lines = [f"X-{110 + i:04d}: ${103.25 + i * 1.17:.2f}." for i in range(168)]
        marker = "Click End Turn to continue. "
    else:
        lines = [f"第{110 + i}号，{103.25 + i * 1.17:.2f}元。" for i in range(58)]
        marker = "任务完成，情绪值+10，"
    if records == "calendar":
        lines = [
            f"{i} August. Lin collected the tickets."
            if english else f"{i} 日，林岚去渡口收齐了当天的船票。"
            for i in range(1, 32)
        ]
    if records == "years":
        lines = [
            f"{i}. Lin saw the last boat off."
            if english else f"{i}。林岚在渡口送走最后一艘船。"
            for i in range(1980, 2020)
        ]
    if records == "price":
        lines = [
            f"The fare was ${i}. Lin kept the ticket and returned to her seat."
            if english else f"这次车费为¥{i}。林岚收好车票，走回车站。"
            for i in range(1, 32)
        ]
    if records == "ticket":
        lines = [
            f"Ticket #{i}. Lin turned and stepped onto the last ferry."
            if english else f"林岚记下票号：{i}。她随后登船，驶向对岸。"
            for i in range(1, 32)
        ]
    ledger = "\n\n".join(lines)
    if action == "remove-instruction":
        initial = marker + ledger
    elif action == "keep-one":
        if records in ("years", "price", "ticket"):
            initial = ledger + (" Click End Turn to continue." if english else "任务完成，情绪值+10。")
        else:
            initial = ledger + "\n\n" + marker.rstrip() + ("风停了。" if not english else "")
    else:
        initial = "\n\n".join([ledger] * (5 if records != "ledger" else 2))
    endpoint.replies.extend([
        Reply(text=initial), Reply(text=lines[0] if action == "keep-one" else ledger),
        Reply(text='{"issues":[]}'), Reply(text=json.dumps(OPTIONS)),
    ])
    chunks = []
    surface = "english" if english else "daily"
    if action == "keep-one":
        with pytest.raises(StoryGenerationFailure):
            run_story(gen, state, surface, chunks.append)
        assert not chunks and len(endpoint.requests) == 2
    else:
        event = run_story(gen, state, surface, chunks.append)
        assert [event.event_description] == chunks == [ledger]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("case", ["recovered", "repair", "exhausted", "remaining"])
def test_scheduled_retry_status_is_for_an_affordable_new_draft(
    endpoint: Endpoint, language: str, daily: bool, case: str
):
    from src.api.services.event_generation_operation import (
        EventGenerationKey,
        EventGenerationOperation,
    )
    from tests.test_generation_prompt_http_contracts import _CHOICES, _NAMES, _PROSE, _event, _state

    level = "expert" if case == "remaining" else "fast"
    generator, _ = setup_story(endpoint, level, daily=daily)
    state = _state(language)
    if not daily:
        state.timeline_version = state.timeline = None
    assert is_daily_timeline(state) is daily
    if case != "repair":
        endpoint.replies.append(Reply(503))
    if case != "recovered":
        endpoint.replies.append(Reply(text="invalid JSON"))
    endpoint.replies.append(Reply(text=_event(language)))
    operation = EventGenerationOperation(EventGenerationKey(1, 52, 0))
    engine = RoundEventGenerator(lambda: state, generator, lambda: language, None, None, None)

    def generate():
        return engine._generate_scheduled_event(
            [{"description": _CHOICES[language][0], "parties": [_NAMES[language]]}],
            state,
            stream_callback=operation.publish_story,
            status_callback=operation.publish_phase,
        )

    if daily and case == "exhausted":
        with pytest.raises(StoryGenerationFailure):
            generate()
    else:
        event = generate()
        assert event is not None and len(event.options) == 3
        if case == "exhausted":
            assert event.event_description and event.event_description != _PROSE[language]
        else:
            assert event.event_description == _PROSE[language]

    snapshot = operation.snapshot_after(-1)
    assert len(endpoint.requests) == (3 if case == "remaining" else 2)
    assert [s for _, s in snapshot.chunks] == ([] if case == "exhausted" else [_PROSE[language]])
    assert snapshot.retry_version == int(case in ("repair", "remaining"))
    if snapshot.retry_version:
        assert snapshot.retry_payload["attempt"] == 2
        assert snapshot.retry_payload["quality_level"] == level
        assert snapshot.retry_payload["max_attempts"] == (5 if daily and level == "expert" else 2)


@pytest.mark.parametrize("language, reason", [("zh", "person"), ("en", "person"), ("zh", "age")])
@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("exhausted", [True, False])
def test_choice_retry_status_requires_a_new_draft(
    endpoint: Endpoint, language: str, reason: str, custom: bool, exhausted: bool
):
    from src.ai.budgets import GenerationBudgetExceeded
    from tests.test_generation_prompt_http_contracts import _CHOICES, _PROSE, _state

    gen, _ = setup_story(endpoint, "fast")
    state = _state(language)
    valid = _PROSE[language]
    invalid = ("我打开了书店。" if language == "zh" else "I opened the shop. ") + valid
    if reason == "age":
        invalid = "林岚今年三十五岁。" + valid
    if exhausted:
        endpoint.replies.append(Reply(503))
    endpoint.replies.extend([Reply(text=invalid), Reply(text=valid)])
    chunks = []
    phases = []

    def generate():
        return StoryService(gen, language).generate_story_continuation(
            valid, _CHOICES[language][0], {}, state.character_settings,
            player_state=state.to_dict(), is_custom=custom,
            stream_callback=chunks.append, status_callback=phases.append,
        )

    if exhausted:
        with pytest.raises(StoryContinuationFailure) as caught:
            generate()
        assert isinstance(caught.value.__cause__, GenerationBudgetExceeded)
        assert not chunks
    else:
        assert generate() == valid
        assert chunks == [valid]
    assert len(endpoint.requests) == 2
    assert phases.count("retry") == int(not exhausted)
    assert phases.count("retrying") == int(not exhausted)


@pytest.mark.parametrize("language, reason", [("zh", "person"), ("en", "person"), ("zh", "age")])
@pytest.mark.parametrize("operation", ["selection", "rewrite", "regenerate"])
@pytest.mark.parametrize("exhausted", [True, False])
def test_edit_retry_status_requires_a_new_draft(
    endpoint: Endpoint, language: str, reason: str, operation: str, exhausted: bool
):
    from src.ai.budgets import GenerationBudgetExceeded
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.game.world_model import WorldModel
    from tests.test_generation_prompt_http_contracts import _PROSE, _state

    gen, _ = setup_story(endpoint, "fast")
    state = _state(language)
    original = _PROSE[language] + (
        "她又回头看向钟楼下的拱门，灰色的石阶上还留着一行浅浅的脚印。"
        if language == "zh" else
        " She looked down at a row of wet footprints on the stone steps beyond the archway."
    )
    first, updated = ("林岚按约", "林岚如约") if language == "zh" else ("Mara arrived", "Mara returned")
    invalid = ("我打开了书店。" if language == "zh" else "I opened the shop. ") + updated
    if reason == "age":
        invalid = "林岚今年三十五岁。" + updated

    def draft(value):
        if operation == "selection":
            return f"<replacement>{value}</replacement>"
        return original.replace(first, value)

    if exhausted:
        endpoint.replies.append(Reply(503))
    endpoint.replies.extend([Reply(text=draft(invalid)), Reply(text=draft(updated))])
    chunks = []
    phases = []

    def generate():
        settings = dict(
            player_state=state.to_dict(), language=language,
            character_settings=state.character_settings, story_context="",
            stream_callback=chunks.append, status_callback=phases.append,
            world_model=WorldModel.from_player_state(state),
        )
        if operation == "regenerate":
            return gen.regenerate_story(last_event_description="The bell rang.", **settings)
        return gen.rewrite_story_segment(
            original, first if operation == "selection" else original, "Change the opening.", **settings
        )

    if exhausted:
        with pytest.raises(StoryRewriteFailure) as caught:
            generate()
        assert isinstance(caught.value.__cause__, GenerationBudgetExceeded)
        assert not chunks
    else:
        assert generate() == original.replace(first, updated)
        assert chunks == [original.replace(first, updated)]
    assert len(endpoint.requests) == 2
    assert phases.count("retry") == int(not exhausted)
    assert phases.count("retrying") == int(not exhausted and (reason == "age" or operation != "regenerate"))


def test_retry_status_rechecks_the_deadline_after_progress_callback(endpoint: Endpoint):
    from src.ai.budgets import (
        GenerationCallTracker, GenerationDeadlineExceeded, NarrativeKind, resolve_scene_budget,
    )
    from src.ai.provider_attempts import AuxiliaryBudget
    from tests.test_generation_prompt_http_contracts import _CHOICES, _PROSE, _state

    gen, _ = setup_story(endpoint, "fast")
    state = _state("zh")
    now = 0.0
    budget = resolve_scene_budget(NarrativeKind.CONTINUATION, "fast", "zh")
    tracker = GenerationCallTracker(budget, clock=lambda: now, deadline=10.0)
    endpoint.replies.append(Reply(text="我打开了书店。" + _PROSE["zh"]))
    phases = []

    def progress(phase):
        nonlocal now
        phases.append(phase)
        if phase == "retrying":
            now = 11.0

    with AuxiliaryBudget(tracker).active(), pytest.raises(StoryContinuationFailure) as caught:
        StoryService(gen).generate_story_continuation(
            _PROSE["zh"], _CHOICES["zh"][0], {}, state.character_settings,
            player_state=state.to_dict(), status_callback=progress,
        )
    assert isinstance(caught.value.__cause__, GenerationDeadlineExceeded)
    assert tracker.prose_calls == len(endpoint.requests) == 1
    assert phases == ["retrying"]
