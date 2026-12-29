"""Paired gate records through real loopback HTTP, SDK, services and SQLite."""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from config.feature_flags import reset_features, set_feature
from src.ai.generator import EventGenerator
from src.ai.models import GameEvent
from src.game.character_creation import CharacterCreator
from src.game.daily_timeline import build_daily_timeline
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from src.game.story_service import StoryService

pytestmark = [pytest.mark.unit, pytest.mark.timeout(15)]
_OPTIONS = {
    "options": [
        {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "持剑下楼查看", "effects": {"energy": -1}},
        {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
    ]
}
_MING = {"era": {"year": 1421, "era_description": "明永乐十九年"}}
_STATE = {
    "player_name": "于谦",
    "age": 25,
    "timeline_version": 2,
    "character_settings": _MING,
    "timeline": build_daily_timeline(start_date="1421-04-10", day_index=1),
    "week": 0,
}


@contextmanager
def local_provider(*replies, model="deepseek-v4-flash", quality="expert"):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            if len(calls) > len(replies):
                self.send_error(400)
                return
            reply = replies[len(calls) - 1]
            text, reason = reply if isinstance(reply, tuple) else (reply, "stop")
            streaming = body.get("stream")
            payload = {
                "id": "local",
                "created": 1,
                "model": model,
                "object": "chat.completion.chunk" if streaming else "chat.completion",
                "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": reason,
                        "delta" if streaming else "message": {"role": "assistant", "content": text},
                    }
                ],
            }
            content = json.dumps(payload)
            if streaming:
                frames = []
                parts = text if isinstance(text, list) else [text]
                for index, fragment in enumerate(parts):
                    # Only the final content frame terminates a completion.
                    payload["choices"][0]["finish_reason"] = reason if index == len(parts) - 1 else None
                    payload["choices"][0]["delta"]["content"] = fragment
                    frames.append(f"data: {json.dumps(payload)}\n\n")
                content = "".join(frames) + "data: [DONE]\n\n"
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if streaming else "application/json"
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        gen = EventGenerator(
            api_key="local-fixture", model=model, quality_level=quality, use_cache=False
        )
        client = gen.ai_client.require_openai_client()
        client.base_url = f"http://127.0.0.1:{server.server_port}/v1"
        try:
            yield gen, calls
        finally:
            client.close()
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture(autouse=True)
def shadow_environment(caplog, monkeypatch):
    from src.observability import story_policy_shadow

    # These contracts assert real comparisons, independently of CI scheduling.
    # Keep caller deadlines and the default worker expiry tests in effect.
    story_policy_shadow._PENDING.join()
    monkeypatch.setattr(story_policy_shadow, "_COMPARISON_WINDOW_SECONDS", float("inf"))
    reset_features()
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "false")
    set_feature("truncation_recovery", True)
    set_feature("unified_narrative_budgets", False)
    caplog.set_level(logging.INFO, logger="diagnostic")
    try:
        yield
    finally:
        story_policy_shadow._PENDING.join()
        reset_features()


def observations(caplog, phase):
    from src.observability.story_policy_shadow import _PENDING

    _PENDING.join()
    return [
        r.event_data
        for r in caplog.records
        if getattr(r, "event_data", {}).get("event") == "story_policy_shadow"
        and r.event_data["phase"] == phase
    ]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("first,reason", [
    pytest.param("将军命他相机行事。", "era_term", id="era"),
    pytest.param("“可我刚刚明明看见……”\n\n于谦在门边停下。", "uncertain_heading", id="heading"),
])
def test_resampling_does_not_change_retry_calls_options_or_callbacks(
    enabled, first, reason, caplog, monkeypatch
):
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100" if enabled else "0")
    second = "他依照将军的嘱咐回到了城门前，手中还攥着一封信。"
    chunks = []
    with local_provider(first, second, json.dumps(_OPTIONS)) as (gen, calls):
        event = gen.generate_round_event(
            player_state={"timeline": _STATE["timeline"], "timeline_version": 2, "week": 0},
            language="zh",
            round_number=0,
            round_context="",
            character_settings=_MING,
            stream_callback=chunks.append,
        )
    assert len(calls) == 3
    assert chunks == [event.event_description] == [second]
    if reason == "uncertain_heading":
        assert "daily_story_heading_forbidden" in calls[1]["messages"][-1]["content"]
    assert len(event.options) == 3
    pairs = observations(caplog, "quick")
    if not enabled:
        assert not pairs
        return
    assert [(p["entry"], p["old_action"], p["new_action"]) for p in pairs] == [
        ("daily", "reject", "warn"),
        ("daily", "accept", "accept"),
    ]
    assert all(p["model"] == "deepseek-v4-flash" and p["quality"] == "expert" for p in pairs)
    assert pairs[0]["reason"] == reason and pairs[0]["evidence_type"] == "ambiguous"
    recorded = json.dumps(pairs, ensure_ascii=False)
    assert all(part not in recorded for part in first.split("\n\n"))


@pytest.mark.parametrize("daily", [True, False], ids=["daily", "weekly"])
@pytest.mark.parametrize("entry", ["round", "scheduled", "legacy"])
def test_title_retry_matches_the_timeline(daily, entry):
    settings = {"era": {"year": 2024, "era_description": "现代城市"}}
    state = {"week": 0}
    if daily:
        state.update(
            timeline_version=2,
            timeline=build_daily_timeline(start_date="2024-04-10", day_index=1),
        )
    rejected = "第一回，林岚错过了渡船。"
    delivered = "林岚赶到渡口，发现船已经开远了。"
    replies = [rejected, delivered, json.dumps(_OPTIONS)]
    if entry == "scheduled":
        replies = [json.dumps({"event_description": s, **_OPTIONS}) for s in (rejected, delivered)]
    chunks = []
    with local_provider(*replies) as (gen, calls):
        if entry == "scheduled":
            player = PlayerState(**state, player_name="林岚", character_settings=settings)
            engine = RoundEventGenerator(lambda: player, gen, lambda: "zh", None, None, None)
            event = engine._generate_scheduled_event(
                [{"description": "赶船", "parties": []}], player, stream_callback=chunks.append
            )
        elif entry == "legacy":
            event = gen.generate_event(
                state, "zh", character_settings=settings, stream_callback=chunks.append
            )
        else:
            event = gen.generate_round_event(
                state, "zh", 0, "", character_settings=settings, stream_callback=chunks.append
            )
    assert len(calls) == len(replies) and len(event.options) == 3
    assert chunks == [event.event_description] == [delivered]
    retry = calls[1]["messages"][-1]["content"]
    if entry != "legacy":
        assert rejected in retry
        assert ("daily_story_heading_forbidden" in retry) == daily
    if daily:
        assert "请使用现代时间线标题" not in retry and "第3周·周一" not in retry
        assert retry.count("删除标题和日期行，直接从人物的动作写起。") == 1
    else:
        assert "请使用现代时间线标题" in retry and "第3周·周一" in retry
        assert "删除标题和日期行" not in retry


@pytest.mark.parametrize("entry", ["rewrite", "selection", "regenerate"])
def test_daily_edit_retry_keeps_the_timeline_and_selection(entry):
    original = "林岚站在渡口，向远处望去。"
    suffix = "\n\n她沿着河岸一直走到桥边，才想起忘了买票。" if entry == "selection" else ""
    rejected = "第一回，林岚错过了渡船。"
    accepted = "林岚赶到渡口，发现船已经开远了。"
    replies = [rejected, accepted]
    if suffix:
        replies = [f"<replacement>{s}</replacement>" for s in replies]
    state = {"week": 0, "timeline": build_daily_timeline(start_date="2024-04-10", day_index=1)}
    settings = {"era": {"year": 2024, "era_description": "现代城市"}}
    chunks = []
    with local_provider(*replies) as (gen, calls):
        if entry == "regenerate":
            body = gen.regenerate_story(state, settings, "", "zh", stream_callback=chunks.append)
        else:
            body = gen.rewrite_story_segment(
                original + suffix, original, "交代渡船去向", settings, "",
                player_state=state, stream_callback=chunks.append,
            )
    assert len(calls) == 2 and chunks == [body] == [accepted + suffix]
    retry = calls[1]["messages"][-1]["content"]
    assert "请使用现代时间线标题" not in retry and "第3周·周一" not in retry
    assert retry.count("删除标题和日期行，直接从人物的动作写起。") == 1


def test_pre_normalization_and_provider_length_are_not_final_delivery(caplog):
    chunks = []
    with local_provider(("医生说手术", "length"), "绝对安全。", json.dumps(_OPTIONS)) as (
        gen,
        calls,
    ):
        event = gen.generate_round_event(
            player_state={"timeline": _STATE["timeline"], "timeline_version": 2, "week": 0},
            language="zh",
            round_number=0,
            round_context="",
            character_settings={},
            stream_callback=chunks.append,
        )
    assert len(calls) == 3 and chunks == [event.event_description]
    assert "绝对安全" not in chunks[0]
    (part,) = observations(caplog, "provider_part")
    assert (part["old_action"], part["new_action"], part["reason"]) == ("cut", "block", "truncated")
    (raw,) = observations(caplog, "normalize")
    assert (raw["old_action"], raw["new_action"], raw["reason"]) == ("normalize", "block", "safety")


@pytest.mark.parametrize(
    "entry", ["opening", "choice", "custom_choice", "regenerate", "scheduled", "resume"]
)
def test_comparison_uses_real_legacy_gate_without_adding_calls_or_changing_text(entry, caplog):
    story = "她终于完成了任务。城外的晚钟响起来。"
    state = PlayerState(**_STATE)
    if entry == "custom_choice":
        replies = [json.dumps({"story_continuation": story, "effects": {"mood": 1}})]
    elif entry == "scheduled":
        story = "于谦听到了晚钟。" + story
        replies = [json.dumps({"event_description": story, **_OPTIONS})]
    elif entry == "resume":
        replies = []
    else:
        replies = [story]
    with local_provider(*replies, quality="fast") as (gen, calls):
        if entry == "opening":
            chunks = []
            delivered = CharacterCreator(gen, language="zh").generate_opening_story(
                _MING,
                "于谦",
                "踏遍山河",
                stream_callback=chunks.append,
            )
            assert "".join(chunks) == delivered == story
        elif entry == "choice":
            assert StoryService(gen).generate_story_continuation("城门", "眺望", {}, _MING) == story
        elif entry == "custom_choice":
            result = StoryService(gen).generate_custom_choice_result("城门", "眺望", _MING)
            assert result["story_continuation"] == story and result["effects"] == {"mood": 1}
        elif entry == "regenerate":
            assert gen.regenerate_story(state.to_dict(), _MING, "", "zh") == story
        else:
            engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
            if entry == "scheduled":
                result = engine._generate_scheduled_event(
                    [{"description": "听钟", "parties": ["于谦"]}],
                    state,
                )
                assert result.event_description == story
            else:
                assert engine._existing_story_satisfies_quick_constraints(
                    existing_story=story,
                    player_state=state.to_dict(),
                    character_settings=_MING,
                    language="zh",
                    resume_source="partial_current_event",
                )
    assert len(calls) == len(replies)
    (gate,) = observations(caplog, "length" if entry == "opening" else "quick")
    assert (gate["entry"], gate["old_action"], gate["new_action"]) == (entry, "accept", "warn")


@pytest.mark.integration
@pytest.mark.parametrize("inherited", [False, True])
def test_daily_rewrite_uses_current_age_in_shadow_without_changing_sqlite_or_option_count(
    caplog, inherited,
):
    from scripts.model_smoke import _create_owned_fixture
    from src.database.db import GameDatabase
    from src.database.models import engine
    from src.game.daily_event_revision import rewrite_daily_event_atomically
    from src.game.game_loop import GameLoop

    assert engine.dialect.name == "sqlite"
    db = GameDatabase()
    user_id, game_id = _create_owned_fixture(language="zh")
    state = PlayerState(**_STATE)
    segment = "他伫立着久久没有说话。"
    original = "于谦登上城楼。\n\n" + segment + "\n\n城外又传来一阵马蹄声。"
    if inherited:
        original += "于谦今年三十五岁。"
    revised = original.replace(segment, "他抬头望去。" if inherited else "于谦今年三十五岁。")
    event = GameEvent(
        event_description=original,
        **_OPTIONS,
        event_id="daily",
        revision=1,
        story_date=state.timeline["current_date"],
    )
    state.current_event_data = event.model_dump()
    assert db.save_game_progress(game_id, state)
    with local_provider(revised, json.dumps(_OPTIONS)) as (gen, calls):
        loop = GameLoop(language="zh", ai_generator=gen, quality_level="expert")
        loop.load_game(db.load_saved_game(game_id, user_id))
        loop.game_id = game_id
        result = rewrite_daily_event_atomically(
            loop,
            full_story=original,
            segment_to_replace=segment,
            user_instruction="标注年龄",
            language="zh",
            persist_callback=lambda cur: db.save_game_progress(game_id, cur),
        )
    (gate,) = observations(caplog, "quick")
    assert (gate["entry"], gate["old_action"], gate["new_action"], gate["reason"]) == (
        "selection",
        "accept",
        "warn" if inherited else "block",
        "fact",
    )
    assert len(calls) == 2 and result.revision == 2
    assert result.event_description == revised
    assert db.load_saved_game(game_id, user_id)["current_event_data"] == result.model_dump()


@pytest.mark.parametrize("entry", ["round", "choice", "rewrite", "regenerate"])
def test_same_unsupported_critical_review_yields_one_advisory_across_conflicting_legacy_branches(
    entry, caplog
):
    from src.game.world_model import WorldModel

    source = "于谦站在青石桥边，静静地听着城外的晚钟。风吹过河岸，水面泛起了一圈圈涟漪。"
    fixed = "于谦收起舆图，走下了城楼。"
    review = json.dumps(
        {
            "issues": [
                {
                    "severity": "CRITICAL",
                    "dimension": "geographic",
                    "description": "sensitive description",
                    "evidence": "sensitive evidence",
                }
            ],
            "should_retry": False,
        }
    )
    replies = [source, review]
    if entry == "choice":
        replies.extend([fixed, json.dumps({"issues": []})])
    if entry == "round":
        replies.append(json.dumps(_OPTIONS))
    state = PlayerState(**_STATE)
    world = WorldModel.from_player_state(state)
    with local_provider(*replies) as (gen, calls):
        args = dict(
            world_model=world, player_state=state.to_dict(), character_settings=_MING, language="zh"
        )
        if entry == "round":
            delivered = gen.generate_round_event(
                **args, round_number=0, round_context=""
            ).event_description
        elif entry == "choice":
            delivered = StoryService(gen).generate_story_continuation(
                "城门", "眺望", {}, _MING, player_state=state.to_dict()
            )
        elif entry == "regenerate":
            delivered = gen.regenerate_story(**args, story_context="")
        else:
            original = source.replace("青石桥", "驿站旁")
            delivered = gen.rewrite_story_segment(
                original, original, "改换地点", story_context="", **args
            )
    assert len(calls) == len(replies)
    assert delivered == (fixed if entry == "choice" else source)
    checks = observations(caplog, "review")
    assert checks[0]["entry"] == ("daily" if entry == "round" else entry)
    assert checks[0]["old_action"] == ("reject" if entry == "choice" else "accept")
    assert checks[0]["new_action"] == "warn"
    assert len(checks) == (2 if entry == "choice" else 1)
    assert "sensitive" not in json.dumps(checks)


@pytest.mark.parametrize("rule", ["invalid_review", "canonical_name_conflict", None])
def test_only_local_parse_failures_prove_an_invalid_review(rule, caplog):
    from src.game.world_model import WorldModel

    state = PlayerState(**_STATE)
    source = "于谦站在青石桥边，静静地听着城外的晚钟。"
    fixed = "于谦收起舆图，走下了城楼。"
    warning = {
        "dimension": "validation_response",
        "rule_code": rule,
        "severity": "WARNING",
        "description": "private reviewer text",
    }
    review = json.dumps({"issues": [warning], "should_retry": False})
    replies = [source, review] if rule else [source, "{", fixed, '{"issues":[]}']
    with local_provider(*replies, json.dumps(_OPTIONS)) as (gen, calls):
        event = gen.generate_round_event(
            world_model=WorldModel.from_player_state(state), player_state=state.to_dict(),
            character_settings=_MING, language="zh", round_number=0, round_context="",
        )
    assert event.event_description == (source if rule else fixed)
    assert len(calls) == (3 if rule else 5)
    checks = observations(caplog, "review")
    assert "private reviewer text" not in json.dumps(checks)
    assert [(r["old_action"], r["new_action"], r.get("reason")) for r in checks] == (
        [("accept", "warn", "advisory")] if rule else
        [("reject", "block", "invalid_review"), ("accept", "accept", None)]
    )


def test_legacy_weekly_round_retains_its_original_answer_and_uses_non_user_model_bucket(caplog):
    with local_provider(
        "They waited for the tide to turn.", json.dumps(_OPTIONS), model="secret-tenant-id"
    ) as (gen, calls):
        event = gen.generate_event(player_state={"week": 0}, language="en", character_settings={})
    assert event.event_description == "They waited for the tide to turn." and len(calls) == 2
    (gate,) = observations(caplog, "quick")
    assert (gate["entry"], gate["old_action"], gate["new_action"], gate["model"]) == (
        "legacy",
        "accept",
        "warn",
        "other",
    )
    assert "secret-tenant-id" not in json.dumps(gate)


@pytest.mark.parametrize("entry", ["opening", "choice", "regenerate"])
def test_length_rejection_is_paired_before_legacy_retry_and_never_streamed(entry, caplog):
    first = "雨" * 1550 + "。"
    final = "暮色渐浓，城内传来了钟声。"
    chunks = []
    with local_provider(first, final) as (gen, calls):
        if entry == "opening":
            delivered = CharacterCreator(gen, language="zh").generate_opening_story(
                _MING,
                "于谦",
                "踏遍山河",
                stream_callback=chunks.append,
            )
        elif entry == "choice":
            delivered = StoryService(gen).generate_story_continuation(
                "城门", "眺望", {}, _MING, stream_callback=chunks.append
            )
        else:
            delivered = gen.regenerate_story(_STATE, _MING, "", "zh", stream_callback=chunks.append)
    assert "".join(chunks) == delivered == final and len(calls) == 2
    pair = observations(caplog, "length")[0]
    assert pair["entry"] == entry and pair["model"] == "deepseek-v4-flash"
    assert (pair["old_action"], pair["new_action"], pair["reason"]) == (
        "reject",
        "block",
        "over_limit",
    )


@pytest.mark.parametrize("entry", ["rewrite", "regenerate", "selection"])
@pytest.mark.parametrize("daily", [True, False])
def test_missing_revision_body_is_observed_without_publishing_or_retrying(entry, daily, caplog):
    from src.ai.story_exceptions import StoryRewriteFailure

    original = "雨停了。于谦收起舆图。城门开了。"
    selection = entry == "selection"
    reply = '{"issues":[],"explanation":"private protocol text"}'
    if selection:
        reply = f"<replacement>{reply}</replacement>"
    chunks = []
    state = _STATE if daily else {"week": 1}
    with local_provider(reply, quality="fast") as (gen, calls):
        with pytest.raises(StoryRewriteFailure):
            if entry == "regenerate":
                gen.regenerate_story(state, _MING, "", "zh", stream_callback=chunks.append)
            else:
                gen.rewrite_story_segment(
                    original, "于谦收起舆图。" if selection else original, "改变地点",
                    story_context="", player_state=state, character_settings=_MING,
                    language="zh", stream_callback=chunks.append,
                )
    assert len(calls) == 1 and not chunks
    (gate,) = observations(caplog, "normalize")
    assert (gate["entry"], gate["old_action"], gate["new_action"], gate["reason"]) == (
        entry, "reject", "block", "format",
    )
    assert "private protocol text" not in json.dumps(gate)


def test_choice_shadow_also_sees_unedited_provider_output_before_professional_guardrail(caplog):
    unsafe = "医生说这场手术绝对安全。"
    with local_provider(unsafe) as (gen, calls):
        delivered = StoryService(gen).generate_story_continuation("城门", "眺望", {}, {})
    assert len(calls) == 1 and "绝对安全" not in delivered
    (raw,) = observations(caplog, "normalize")
    assert (raw["entry"], raw["old_action"], raw["reason"]) == ("choice", "normalize", "safety")


def test_first_day_harness_result_never_changes_the_delivery_path(caplog, monkeypatch):
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    story = "于谦推开了窗户。\n\n他一边收拾书案上的舆图，一边望着门外的两棵树。"
    state = {**_STATE, "timeline": build_daily_timeline(start_date="1421-04-10", day_index=0)}
    with local_provider(story, json.dumps(_OPTIONS), quality="fast") as (gen, calls):
        event = gen.generate_round_event(
            player_state=state,
            language="zh",
            round_number=0,
            round_context="",
            character_settings=_MING,
        )
    assert event.event_description == story and len(calls) == 2
    (pair,) = observations(caplog, "harness")
    assert (pair["entry"], pair["quality"], pair["old_action"]) == ("first_day", "fast", "accept")


@pytest.mark.parametrize("kind", ["prose", "validation", "option"])
def test_provider_filter_is_a_safety_stop_only_for_tracked_prose(kind, caplog):
    from src.ai.budgets import GenerationCallTracker, resolve_narrative_budget

    tracker = GenerationCallTracker(resolve_narrative_budget("round", "generate", "expert", "zh"))
    tracker.consume(kind)
    with local_provider(("sensitive", "content_filter")) as (gen, calls):
        with pytest.raises(ValueError, match="finish reason"):
            gen.ai_client.call("system", "story", generation_tracker=tracker)
    pairs = observations(caplog, "provider_part")
    if kind == "prose":
        (pair,) = pairs
        assert (pair["old_action"], pair["new_action"], pair["reason"]) == (
            "filter",
            "block",
            "safety",
        )
        assert "sensitive" not in json.dumps(pair)
    else:
        assert pairs == []
    assert len(calls) == tracker.total_calls == 1


def test_opening_preview_is_never_replaced_even_when_the_follow_up_story_fits(caplog):
    intro = "孩子走到渡口。"
    changed = "天空亮了。渡船刚刚靠岸。"
    chunks = []
    with local_provider([intro, "雨" * 700 + "。"], changed, changed) as (gen, calls):
        with pytest.raises(ValueError, match="preview"):
            CharacterCreator(gen, language="zh").generate_opening_story(
                _MING, "于谦", "踏遍山河", stream_callback=chunks.append
            )
    assert chunks == [intro] and len(calls) == 3
    pairs = observations(caplog, "length")
    assert [pair["reason"] for pair in pairs] == ["over_limit", "changed_prefix"]
    assert all(pair["old_action"] == "reject" and pair["new_action"] == "block" for pair in pairs)


def test_delayed_observation_still_checks_content_and_respects_explicit_deadlines(caplog):
    from src.observability.story_policy_shadow import observe_story

    entered = threading.Event()
    resume = threading.Event()

    class HoldOneReport(logging.Handler):
        def emit(self, record):
            entered.set()
            resume.wait(timeout=4)

    sink = HoldOneReport()
    logger = logging.getLogger("diagnostic.story_policy_shadow")
    logger.addHandler(sink)
    try:
        def submit(phase, **kwargs):
            observe_story("风停了。", entry="round", phase=phase, old_action="accept", language="zh", **kwargs)

        submit("quick")
        assert entered.wait(timeout=3)
        submit("length")
        submit("length", deadline=0)
        # Hold the real worker past its normal 250 ms observation window.
        assert not resume.wait(timeout=0.32)
    finally:
        resume.set()
        logger.removeHandler(sink)

    first, expired = observations(caplog, "length")
    assert first["outcome"] == "compared" and first["new_action"] == "accept"
    assert expired["outcome"] == "timeout" and "new_action" not in expired


@pytest.mark.parametrize("language,story", [
    ("zh", "她翻开那本旧书，正要"),
    ("en", "She turned the key and was about to"),
    ("zh", "巷口的灯还亮着"),
])
def test_uncertain_ending_is_not_a_transport_failure(language, story):
    from src.ai.story_policy import StoryCandidate, evaluate_story

    decision = evaluate_story(StoryCandidate(story, language))
    assert decision.action == "warn"
    finding = decision.primary
    assert finding.code == "uncertain_ending"
    assert finding.confidence == "low" and finding.span is None
    cut = evaluate_story(StoryCandidate(story, language, truncated=True))
    assert cut.action == "block" and cut.primary.code == "truncated"


@pytest.mark.parametrize("enabled", [False, True])
def test_stop_ending_warning_never_changes_streaming_or_option_calls(enabled, caplog, monkeypatch):
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100" if enabled else "0")
    story = "夜色从河岸退去，柜台上的账册露出一小角。她伸手去拿，却"
    chunks = []
    with local_provider(story, json.dumps(_OPTIONS)) as (gen, calls):
        event = gen.generate_round_event(
            player_state={"timeline": _STATE["timeline"], "timeline_version": 2, "week": 0},
            language="zh",
            round_number=0,
            round_context="",
            character_settings={},
            stream_callback=chunks.append,
        )
    assert len(calls) == 2 and len(event.options) == 3
    assert chunks == [event.event_description] == [story]
    pairs = observations(caplog, "quick")
    if not enabled:
        assert not pairs
        return
    (seen,) = pairs
    assert (seen["old_action"], seen["new_action"]) == ("accept", "warn")
    assert seen["reason"] == "uncertain_ending" and seen["confidence"] == "low"
    assert "账册" not in json.dumps(pairs, ensure_ascii=False)
