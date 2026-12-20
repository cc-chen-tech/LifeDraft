"""Test the decision to publish, not the old dictionary of legitimate phrases."""

import json

import pytest

from src.ai.harness.era_validator import validate_era_consistency
from src.ai.harness.validators import validate_no_meta_narration
from src.ai.quick_validator import quick_validate_story
from src.ai.story_generator import StoryGenerator
from src.game.daily_timeline import build_daily_timeline
from tests.story_provider import provider

pytestmark = pytest.mark.unit

MING = {"era": {"era_description": "明永乐十九年"}}


@pytest.mark.parametrize("text,language,settings", [
    ("The room took an unaccountable turn as the painter listened.", "en", {}),
    ("A stranger set out to turn this place into a café.", "en", {}),
    ("The visitor weighed Mara’s level in silence.", "en", {}),
    ("She wondered whether the system would outlast the city.", "en", {}),
    ("A single option lay between the covers of the book.", "en", {}),
    ("村口有个修理暖气系统的摊子。她讲起了这个故事。", "zh", {}),
    ("他写下“系统”二字，决定明天再想。", "zh", {}),
    ("你且相机行事，不可贻误。", "zh", MING),
    ("只宜相机定夺。", "zh", MING),
    ("京东旧驿一别，愿君百事安乐。", "zh", MING),
])
def test_ambiguous_words_do_not_veto_a_delivery(text, language, settings):
    result = quick_validate_story(text, character_settings=settings, language=language)
    assert result.passed and not result.issues and not result.hard_findings
    assert result.findings and not result.repair_spans
    assert all(f.confidence < 0.5 for f in result.findings)
    assert validate_no_meta_narration(text, {})[0]
    if settings:
        assert validate_era_consistency(text, {"era_type": "ancient"})[0]


@pytest.mark.parametrize("signal,language,command", [
    ("Mara unwrapped a level.", "en", "Click End Turn."),
    ("She ran the system.", "en", "Select the next level."),
    ("Mara had to turn the key.", "en", "Click Load."),
    ("路口的孩子在玩游戏。", "zh", "点击存档。"),
    ("他仔细翻阅卷宗。", "zh", "作为AI，我来为你生成故事。"),
    ("军令上说相机行事。", "zh", "他拿出手机刷视频。"),
])
def test_only_the_definite_error_requires_an_edit(signal, language, command):
    for text in (signal + " " + command, command + " " + signal):
        result = quick_validate_story(text, character_settings=MING, language=language)
        assert not result.passed and result.hard_findings and result.repair_spans
        assert all(text.index(command) <= a < b <= text.index(command) + len(command)
                   for a, b, _ in result.repair_spans)
        if "手机" not in command:
            assert not validate_no_meta_narration(text, {})[0]


def test_warning_and_interface_instruction_have_different_delivery_costs(monkeypatch):
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    body = "The room took an unaccountable turn. " + "Rain tapped on the glass. " * 103 + "Mara closed the door."
    choices = json.dumps({"options": [
        {"text": "Check the latch", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "Wait until morning", "effects": {"energy": -1}},
        {"text": "Read the note", "effects": {"knowledge": 1}},
    ]})
    for candidate in (body, body + " Click End Turn."):
        chunks = []
        with provider((candidate, "stop"), (choices, "stop")) as (gen, requests, _):
            gen.story_gen = StoryGenerator(gen.ai_client, "expert")
            event = gen.generate_round_event(
                player_state={"timeline": build_daily_timeline(start_date="2026-09-10", day_index=1),
                              "timeline_version": 2, "week": 0},
                language="en", stream_callback=chunks.append,
                character_settings={}, round_number=0, round_context="",
            )
        assert len(requests) == 2
        assert chunks == [event.event_description] == [body]
        assert event.delivery_notice is None and len(event.options) == 3
        assert body in requests[-1][0]["messages"][-1]["content"]


@pytest.mark.parametrize("dimension", ["style", "literary_quality", "pacing", "tone", "文风"])
def test_critical_literary_opinion_remains_advisory_but_continuity_still_blocks(dimension):
    from src.ai.consistency_validator import ConsistencyValidator

    judge = ConsistencyValidator(None)
    issues = [{"dimension": dimension, "severity": "CRITICAL", "description": "Too quiet."}]
    opinion = judge._parse_validation_response(json.dumps({"issues": issues, "should_retry": True}), "en")
    assert opinion.passed and not opinion.has_critical_issues
    assert len(opinion.warning_issues) == 1
    issues.append({"dimension": "causality", "severity": "CRITICAL",
                   "description": "Meets someone who died.", "evidence": "Her father arrived."})
    both = judge._parse_validation_response(json.dumps({"issues": issues, "should_retry": True}), "en")
    assert not both.passed and [i.dimension for i in both.critical_issues] == ["causality"]


@pytest.mark.parametrize("operation", ["opening", "regenerate", "rewrite", "choice", "custom"])
def test_one_sentence_edit_preserves_surrounding_prose_and_effects(monkeypatch, operation):
    from src.ai.story_rewriter import StoryRewriter
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    before = "一叶轻舟停在石桥下。" + "朝雾很浓。" * 17 + "\n\n"
    after = "\n\n" + "薄雾散了。" * 17 + "她转身登船。"
    wrong = "她拿出手机刷视频。"
    correction = "她从袖中取出一卷书。"
    body = before + wrong + after
    expected = before + correction + after
    chunks = []
    effects = {"mood": 1, "energy": -1}
    initial = json.dumps({"story_continuation": body, "effects": effects}) if operation == "custom" else body
    state = {"timeline": {"version": 2}, "week": 0}
    with provider((initial, "stop"), (correction, "stop")) as (gen, calls, _):
        if operation == "opening":
            result = CharacterCreator(gen, language="zh").generate_opening_story(
                MING, "林岚", "游历山川", stream_callback=chunks.append,
            )
        elif operation == "regenerate":
            result = StoryRewriter(gen.ai_client).regenerate_story(
                state, MING, "", language="zh", stream_callback=chunks.append,
            )
        elif operation == "rewrite":
            original = before + "她一动不动。" + after
            result = StoryRewriter(gen.ai_client).rewrite_story_segment(
                original, "她一动不动。", "取书", MING, "", language="zh",
                player_state=state, stream_callback=chunks.append,
            )
        elif operation == "choice":
            result = StoryService(gen, language="zh").generate_story_continuation(
                "渡口。", "登船。", {}, MING, stream_callback=chunks.append,
            )
        else:
            received = StoryService(gen, language="zh").generate_custom_choice_result(
                "渡口。", "登船。", MING,
            )
            result = received["story_continuation"]
            assert received["effects"] == effects
        assert result == expected
        if operation != "custom":
            assert "".join(chunks) == result
        assert len(calls) == 2
        request = calls[-1][0]
        assert request["max_tokens"] <= 512
        prompt = request["messages"][-1]["content"]
        assert json.loads(prompt.splitlines()[-1])["target"] == wrong
        assert "一叶轻舟" not in prompt and "她转身登船" not in prompt


@pytest.mark.parametrize("position", ["start", "tail"])
def test_opening_can_drop_bare_control_without_leaking_it(position):
    from src.game.character_creation import CharacterCreator

    story = "Mara lifted the latch. The rain stopped."
    raw = "Click End Turn. " + story if position == "start" else story + " Click End Turn."
    chunks = []
    with provider((raw, "stop")) as (gen, calls, _):
        result = CharacterCreator(gen, language="en").generate_opening_story(
            {}, "Mara", "Study the stars", stream_callback=chunks.append,
        )
        assert result == story == "".join(chunks)
        assert len(calls) == 1


@pytest.mark.parametrize("story", [
    "她在洛阳转车，看了一本写唐朝的书。",
    "他明朝就要出发了，此刻还在长安街上。",
    "他在茶楼谈起科举。邻桌的女孩捡到一枚铜钱。",
    "Viktor parked outside the studio.",
    "公交站的电子眼亮了。",
])
def test_modern_mention_is_not_time_travel(story):
    context = {"era_type": "modern"}
    assert validate_era_consistency(story, context)[0]
    for combined in (story + "他付了三百文铜钱。", "他付了三百文铜钱。" + story):
        valid, _, info = validate_era_consistency(combined, context)
        assert not valid
        assert [combined[a:b] for a, b in info["spans"]] == ["铜钱"]


@pytest.mark.parametrize("story", [
    "粮仓设在京东路。", "他在京东官道赶路。", "他凭空调来三百精兵。", "又有一批平板车运到。", "他用平板车拉货。",
    "只凭这身手，手机敏些便好。", "记下军令，相机行事。",
])
def test_historical_mention_is_not_in_itself_an_anachronism(story):
    assert validate_era_consistency(story, {"era_type": "ancient"})[0]


def _delivery(caplog):
    events = [
        r.event_data for r in caplog.records
        if getattr(r, "event_data", {}).get("event") == "story_delivery"
    ]
    assert len(events) == 1
    return events[0]


def _choices():
    return {"options": [
        {"text": "Inspect the hinge", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "Call the keeper", "effects": {"energy": -1}},
        {"text": "Read the chart", "effects": {"knowledge": 1}},
    ]}


@pytest.mark.parametrize("legacy_entry", [False, True])
def test_every_daily_condensation_uses_the_latest_draft_without_leaking_it(caplog, monkeypatch, legacy_entry):
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    caplog.set_level("INFO", logger="diagnostic")
    first = "The blue notebook. " + "Rain fell. " * 480 + "A boat left."
    second = "The white notebook. " + "Clouds moved. " * 451 + "She folded the chart."
    final = "The white notebook. " + "Mara traced the map. " * 140 + "She folded the chart."
    drafts = [first, second, final] if not legacy_entry else [first, final]
    chunks = []
    with provider(*[(d, "stop") for d in drafts + [json.dumps(_choices())]]) as (gen, calls, _):
        gen.story_gen = StoryGenerator(gen.ai_client, "expert")
        params = dict(
            player_state={"week": 0, "timeline": {"version": 2, "day_index": 1}},
            language="en", character_settings={}, stream_callback=chunks.append,
        )
        if legacy_entry:
            event = gen.generate_event(**params)
        else:
            event = gen.generate_round_event(**params, round_number=0, round_context="")
    assert chunks == [event.event_description] == [final]
    assert len(calls) == len(drafts) + 1
    for i, previous in enumerate(drafts[:-1]):
        prompt = calls[i + 1][0]["messages"][-1]["content"]
        assert previous.strip() in prompt
        assert "fresh sentences" not in prompt
        if i:
            assert first.strip() not in prompt
    record = _delivery(caplog)
    assert record["model_calls"] == len(calls)
    assert record["condensations"] == len(drafts) - 1 and record["full_rewrites"] == 0
    assert not record["first_draft_direct"] and not record["used_fallback"]


def test_scheduled_draft_can_be_repaired_before_its_precomputed_choices_are_used(caplog):
    from src.game.round.event_generator import RoundEventGenerator
    from src.game.state import PlayerState

    caplog.set_level("INFO", logger="diagnostic")
    state = PlayerState(player_name="Mara", age=25, timeline_version=2,
                        timeline=build_daily_timeline(start_date="2026-09-12", day_index=1))
    story = "Mara studied the chart. The harbour took a sharp turn."
    response = {"event_description": story + " Click End Turn.", **_choices()}
    chunks = []
    with provider((json.dumps(response), "stop")) as (gen, calls, _):
        engine = RoundEventGenerator(lambda: state, gen, lambda: "en", None, None, None)
        event = engine._generate_scheduled_event(
            [{"description": "Study the chart", "parties": ["Mara"]}], state, stream_callback=chunks.append,
        )
    assert event.event_description == story and len(event.options) == 3
    assert chunks == [story] and len(calls) == 1
    record = _delivery(caplog)
    assert record["local_edits"] == 1 and record["model_calls"] == 1
    assert record["rejected_drafts"] == [1] and not record["first_draft_direct"]


@pytest.mark.parametrize("text,language", [
    ("She could choose another option.", "en"),
    ("He decided to choose the cheaper option.", "en"),
    ("She wanted to save the last chapter for tomorrow.", "en"),
    ("The player controls the bow with her right hand.", "en"),
    ("Tap the table when it is your turn.", "en"),
    ("The shepherd LED his flock across the hills.", "en"),
    ("他把平板车拉出了门。", "zh"),
    ("几个孩童约定等雨停后再开始游戏。", "zh"),
    ("于谦说：“我给你写一个故事。”", "zh"),
])
def test_a_generic_action_and_an_ambiguous_object_are_not_a_command(text, language):
    result = quick_validate_story(text, character_settings=MING, language=language)
    assert result.passed and not result.repair_spans and not result.issues
    assert result.warnings
    assert validate_no_meta_narration(text, {})[0]


@pytest.mark.parametrize("command,language,code", [
    ("Save to a new slot.", "en", "FORBIDDEN_META_WORD"),
    ("Hold the level-up button for ten seconds.", "en", "FORBIDDEN_META_WORD"),
    ("She was holding the level‑up button.", "en", "FORBIDDEN_META_WORD"),
    ("The level up menu closed.", "en", "FORBIDDEN_META_WORD"),
    ("点击继续。", "zh", "FORBIDDEN_META_WORD"),
    ("系统提示：你获得了100点经验值。", "zh", "FORBIDDEN_META_WORD"),
    ("她用手机给家人打了个电话。", "zh", "ERA_MISMATCH"),
])
def test_interface_and_device_use_must_have_direct_evidence(command, language, code):
    result = quick_validate_story(command, character_settings=MING, language=language)
    assert not result.passed and {f.code for f in result.hard_findings} == {code}
    assert result.repair_spans and all(c == code for _, _, c in result.repair_spans)


@pytest.mark.parametrize("scheduled", [False, True])
def test_bad_options_are_repaired_without_regenerating_corrected_story(scheduled):
    from src.game.round.event_generator import RoundEventGenerator
    from src.game.state import PlayerState

    state = PlayerState(player_name="于谦", age=25, timeline_version=2, character_settings=MING,
                        timeline=build_daily_timeline(start_date="2026-09-12", day_index=1))
    story = "于谦登上城楼。他拿出手机查看地图。城外又传来一阵马蹄声。"
    corrected = "他展开一张旧舆图。"
    good = {"text": "叫来守卫询问情况", "effects": {"mood": 2}, "likely_choice": True}
    choices = {"options": [
        {"text": "打开手机查看路线", "effects": {"energy": -1}},
        {"text": "点击存档后下楼查看", "effects": {"energy": -2}},
        good,
    ]}
    valid = {"options": [
        {"text": "绕到城门查看来人", "effects": {"energy": -2}},
        {"text": "沿图上路线寻找伏兵", "effects": {"energy": -1}},
    ]}
    if scheduled:
        initial = json.dumps({"event_description": story, **choices})
        with provider((initial, "stop"), (corrected, "stop")) as (gen, calls, _):
            engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
            event = engine._generate_scheduled_event(
                [{"description": "登楼", "parties": ["于谦"]}], state,
            )
        assert len(calls) == 2
    else:
        from src.ai.option_generator import OptionGenerator

        with provider((json.dumps(choices), "stop"), (json.dumps(valid), "stop")) as (gen, calls, _):
            event = OptionGenerator(gen.ai_client).generate_options_only(
                story.replace("他拿出手机查看地图。", corrected), state.model_dump(), MING, language="zh",
            )
        assert len(calls) == 2
    assert corrected in event.event_description and len(event.options) == 3
    assert any(o.text == good["text"] and o.effects == good["effects"] for o in event.options)
    assert not any(w in o.text for w in ("手机", "存档") for o in event.options)


@pytest.mark.parametrize("text", [
    "她修好了供暖系统：热水终于流进屋里。屋檐上的雪开始融化。",
    "他有自己的规则：说过的话必须兑现。",
    "她反复摸索那件木模型：上面还有父亲的刀痕。",
    "她在墙上写下【水循环系统】几个字。",
    "他记下这段判定：此事与他无关。",
    "她写下【状态：精力充沛】，随后收起了本子。",
    "能源计划名为 Energy 80，父亲曾参与其中。",
    "她作为一个AI助手，负责替客人登记来意。",
])
def test_normalization_cannot_silently_remove_prose(text, caplog):
    from src.game.story_service import StoryService

    caplog.set_level("INFO", logger="diagnostic")
    chunks = []
    with provider((text, "stop")) as (gen, calls, _):
        result = StoryService(gen, language="zh").generate_story_continuation(
            "准备回家。", "沿旧路走。", {}, {}, stream_callback=chunks.append,
        )
    assert result == text and chunks == [text]
    assert len(calls) == 1 and _delivery(caplog)["first_draft_direct"]


@pytest.mark.parametrize("operation", ["opening", "choice", "regenerate", "rewrite"])
@pytest.mark.parametrize("empty", ["", "。！！"])
def test_missing_prose_uses_a_bounded_recovery_before_delivery(operation, empty, caplog):
    from src.ai.story_rewriter import StoryRewriter
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    caplog.set_level("INFO", logger="diagnostic")
    assert not quick_validate_story(empty).passed
    valid = "船在风中摇晃。她撑开了伞。"
    chunks = []
    state = {"timeline": {"version": 2}, "week": 0}
    with provider((empty, "stop"), (valid, "stop")) as (gen, calls, _):
        if operation == "opening":
            result = CharacterCreator(gen, language="zh").generate_opening_story(
                {}, "小雨", "游历山川", stream_callback=chunks.append,
            )
        elif operation == "choice":
            result = StoryService(gen, language="zh").generate_story_continuation(
                "风起了。", "去码头。", {}, {}, stream_callback=chunks.append,
            )
        elif operation == "regenerate":
            result = StoryRewriter(gen.ai_client).regenerate_story(
                state, {}, "", language="zh", stream_callback=chunks.append,
            )
        else:
            result = StoryRewriter(gen.ai_client).rewrite_story_segment(
                "船在风中摇晃。她收起了伞。", "她收起了伞。", "撑开伞", {}, "", player_state=state,
                language="zh", stream_callback=chunks.append,
            )
    assert result == valid == "".join(chunks) and len(calls) == 2
    record = _delivery(caplog)
    assert record["drafts"] == 1 and record["model_calls"] == 2
    assert record["full_rewrites"] == 0 and not record["used_fallback"]


def _ming_state():
    from src.game.state import PlayerState

    return PlayerState(
        player_name="于谦", age=25, timeline_version=2,
        character_settings={"name": "于谦", "era": {"year": 1421, "era_description": "明永乐十九年"},
                            "age": {"age": 25}},
        timeline=build_daily_timeline(start_date="1421-04-10", day_index=1),
    )


def _ming_options():
    return [
        {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "持剑下楼查看", "effects": {"energy": -1}},
        {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
    ]


@pytest.mark.parametrize("outcome", ["success", "conflict", "persistence_error"])
def test_daily_rewrite_checks_facts_before_options_and_counts_the_complete_operation(outcome, caplog):
    from types import SimpleNamespace

    from src.ai.models import GameEvent
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.game.daily_event_revision import rewrite_daily_event_atomically

    caplog.set_level("INFO", logger="diagnostic")
    state = _ming_state()
    original = "于谦登上城楼。他伫立着久久没有说话。城外又传来一阵马蹄声。"
    wrong = original.replace("他伫立着久久没有说话。", "他拿出手机查看地图。")
    replacement = "于谦今年三十五岁。" if outcome == "conflict" else "他展开一张旧舆图。"
    options = _ming_options()
    initial = GameEvent(event_description=original, options=options, event_id="sample",
                        story_date=state.timeline["current_date"], revision=1)
    state.current_event_data = initial.model_dump()
    before = state.model_dump()

    with provider((wrong, "stop"), (replacement, "stop"), (json.dumps({"options": options}), "stop")) as (
        gen, calls, events,
    ):
        loop = SimpleNamespace(ai_generator=gen, player_state=state, current_event=initial)

        def perform():
            return rewrite_daily_event_atomically(
                loop, full_story=original, segment_to_replace="他伫立着久久没有说话。",
                user_instruction="看看舆图", language="zh", persist_callback=lambda state: outcome != "persistence_error",
            )

        if outcome == "success":
            committed = perform()
            assert replacement in committed.event_description and committed.revision == 2
        else:
            with pytest.raises(StoryRewriteFailure if outcome == "conflict" else RuntimeError):
                perform()
            assert loop.current_event == initial and before == state.model_dump()

    record = _delivery(caplog)
    assert record["phase"] == "rewrite" and (record["outcome"] == "success") == (outcome == "success")
    assert record["model_calls"] == len(calls) == (2 if outcome == "conflict" else 3)
    assert record["options"] == int(outcome != "conflict") and record["total_tokens"] == 11 * len(calls)
    assert {e["delivery_id"] for e in events} == {record["delivery_id"]}


@pytest.mark.parametrize("mode", ["too_long", "control", "conflict"])
def test_pending_draft_is_repaired_before_regenerating_options_and_streaming(mode, caplog):
    from src.ai.models import RecoverableGameEvent
    from src.ai.story_exceptions import StoryGenerationFailure
    from src.game.round.character_introduction import CharacterIntroductionService
    from src.game.round.event_generator import RoundEventGenerator

    caplog.set_level("INFO", logger="diagnostic")
    state = _ming_state()
    short = "于谦登上城楼。" + "城外又传来一阵马蹄声。" * 20
    original = short + ("点击存档。" if mode == "control" else "城外又传来一阵马蹄声。" * 200)
    replies = [(json.dumps({"options": _ming_options()}), "stop")]
    if mode != "control":
        replies.insert(0, (short + ("于谦今年三十五岁。" if mode == "conflict" else ""), "stop"))
    with provider(*replies) as (gen, calls, _):
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", CharacterIntroductionService(lambda: state, None),
                                     None, None)
        engine.current_event = RecoverableGameEvent(event_description=original, options=[])
        state.current_event_data = engine.current_event.model_dump()
        before = state.model_dump()
        chunks = []
        if mode == "conflict":
            with pytest.raises(StoryGenerationFailure):
                engine.generate_round_event(stream_callback=chunks.append)
            assert not chunks and len(calls) == 1 and state.model_dump() == before
            assert engine.current_event.event_description == original
        else:
            result = engine.generate_round_event(stream_callback=chunks.append)
            assert result.event_description == state.current_event_data["event_description"] == short
            assert chunks == [short] and len(calls) == len(replies)
            assert short in calls[-1][0]["messages"][-1]["content"]
            assert original not in calls[-1][0]["messages"][-1]["content"]
            assert _delivery(caplog)["model_calls"] == len(calls)
        if mode != "control":
            assert original in calls[0][0]["messages"][-1]["content"]


def test_remove_only_the_state_record_with_its_delimiters():
    from src.ai.text_quality import normalize_generated_story

    assert normalize_generated_story("【系统：精力+5】她走了。") == "她走了。"


def test_budget_refusal_does_not_count_as_another_rewrite(caplog):
    from src.ai.budgets import (GenerationBudgetExceeded, GenerationCallTracker, GenerationOperation,
                                NarrativeKind, resolve_narrative_budget)
    from src.observability.story_delivery import note_draft, observe_story_delivery

    caplog.set_level("INFO", logger="diagnostic")
    tracker = GenerationCallTracker(resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "fast", "en",
    ))
    for _ in range(tracker.budget.prose_call_limit):
        tracker.consume("prose")

    @observe_story_delivery("round")
    def attempt():
        note_draft("The barometer fell.")
        with provider() as (gen, calls, _):
            with pytest.raises(GenerationBudgetExceeded):
                StoryGenerator(gen.ai_client)._call_required_round_story(
                    generation_tracker=tracker, language="en", retry_action="full_rewrite",
                    system_prompt="Write fiction.", user_prompt="Revise the scene.",
                )
            assert not calls
        return "The barometer fell."

    attempt()
    record = _delivery(caplog)
    assert record["first_draft_direct"] and record["full_rewrites"] == 0


@pytest.mark.parametrize("issue", ["empty", "cut"])
def test_unusable_local_model_reply_keeps_original_error_for_bounded_recovery(issue):
    from src.ai.story_delivery import review_prose
    from src.ai.truncation_recovery import AIResponseTruncatedError

    text = "于谦登上城墙。他掏出手机拍了照。门外传来马嘶。"

    def bad_reply(prompt):
        if issue == "empty":
            raise ValueError("Empty sentence")
        raise AIResponseTruncatedError(max_tokens=512)

    story, result = review_prose(
        text, language="zh", tracker=None, replace=bad_reply,
        check=lambda draft: quick_validate_story(draft, language="zh", character_settings=MING),
    )
    assert story == text and not result.passed and result.hard_findings[0].code == "ERA_MISMATCH"


@pytest.mark.parametrize("edited", [False, True])
def test_scheduled_facts_checked_before_delivery_and_choice_repair(edited, caplog, monkeypatch):
    from src.ai.option_generator import OptionGenerator
    from src.game.round.event_generator import RoundEventGenerator

    caplog.set_level("INFO", logger="diagnostic")
    state = _ming_state()
    snapshot = state.model_dump()
    mistake = "于谦今年三十五岁。"
    original = "于谦登上城楼。" + ("他拿出手机查看地图。" if edited else mistake) + "城外响起马蹄声。"
    good = "于谦登上城楼。他展开一张旧舆图。城外响起马蹄声。"

    def event(text):
        return json.dumps({"event_description": text, "options": _ming_options()}), "stop"

    prepared = []
    complete = OptionGenerator.complete_new_event_options

    def observe(*args, **kwargs):
        prepared.append(kwargs["story_description"])
        return complete(*args, **kwargs)

    monkeypatch.setattr(OptionGenerator, "complete_new_event_options", staticmethod(observe))
    replies = [event(original), event(good)]
    if edited:
        replies.insert(1, (mistake, "stop"))
    published = []
    with provider(*replies) as (gen, calls, _):
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
        received = engine._generate_scheduled_event(
            [{"description": "登楼", "parties": ["于谦"]}], state, stream_callback=published.append,
        )
    assert prepared == published == [good] and received.event_description == good
    assert len(calls) == len(replies) and state.model_dump() == snapshot
    prompt = calls[-1][0]["messages"][-1]["content"]
    assert mistake in prompt and "25" in prompt
    record = _delivery(caplog)
    assert record["rejected_drafts"] == ([1, 2] if edited else [1])
    assert record["full_rewrites"] == 1 and record["local_edits"] == int(edited)


@pytest.mark.parametrize("block", [
    "【状态：精力80，情绪60，知识20】",
    "【状态栏：精力值 80，情绪值 +5，财富值：30】",
    "【状态】energy 80, mood 60, knowledge 20",
])
def test_explicit_state_records_are_removed_before_streaming_without_a_model_call(block, caplog):
    from src.ai.text_quality import normalize_generated_story, validate_narrative_quality
    from src.game.story_service import StoryService

    text = "船在风中摇晃。她撑开了伞。"
    raw = text + block
    caplog.set_level("INFO", logger="diagnostic")
    assert "internal_state_leak" in validate_narrative_quality(raw)
    assert normalize_generated_story(raw) == text
    chunks = []
    with provider((raw, "stop")) as (gen, calls, _):
        result = StoryService(gen, language="zh").generate_story_continuation(
            "等船靠岸。", "走上甲板。", {}, {}, stream_callback=chunks.append,
        )
    assert result == text and chunks == [text] and len(calls) == 1
    record = _delivery(caplog)
    assert record["rejected_drafts"] == [1] and record["drafts"] == 2
    assert not record["first_draft_direct"] and record["local_edits"] == 1


@pytest.mark.parametrize("intro", [
    "作为一个AI语言模型，以下是根据你的设定生成的故事。",
    "作为一名人工智能助手，我不能访问你的记录。",
    "作为 AI 模型，下面是续篇。",
])
def test_model_self_identification_is_located_for_local_repair(intro):
    text = intro + "于谦收起舆图，走下城楼。"
    quick = quick_validate_story(text, language="zh")
    assert not quick.passed and not validate_no_meta_narration(text, {})[0]
    assert "no_meta_narration" in {f.code for f in quick.hard_findings}
    assert quick.repair_spans and all(0 <= a < b <= len(intro) for a, b, _ in quick.repair_spans)


@pytest.mark.parametrize("artifact", [
    "【状态：精力80，情绪60，知识20】",
    "作为一个AI语言模型，以下是根据你的设定生成的故事。",
])
def test_standalone_headers_never_enter_an_opening_preview(artifact, caplog):
    from src.game.character_creation import CharacterCreator

    caplog.set_level("INFO", logger="diagnostic")
    story = "船在风中摇晃。她撑开了伞。"
    chunks = []
    with provider((artifact + story, "stop")) as (gen, calls, _):
        result = CharacterCreator(gen, language="zh").generate_opening_story(
            {}, "小雨", "游历山川", stream_callback=chunks.append,
        )
    assert "".join(chunks) == result == story and len(calls) == 1
    assert _delivery(caplog)["local_edits"] == 1


def test_scheduled_facts_survive_exhaustion_of_fast_budget(caplog):
    from src.ai.story_exceptions import StoryGenerationFailure
    from src.game.round.event_generator import RoundEventGenerator

    caplog.set_level("INFO", logger="diagnostic")
    state = _ming_state()
    initial = json.dumps({"event_description": "于谦登上城楼。他拿出手机查看地图。", "options": _ming_options()})
    chunks = []
    with provider((initial, "stop"), ("于谦今年三十五岁。", "stop")) as (gen, calls, _):
        gen.quality_level = "fast"
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
        with pytest.raises(StoryGenerationFailure) as exc:
            engine._generate_scheduled_event(
                [{"description": "登楼", "parties": ["于谦"]}], state, stream_callback=chunks.append,
            )
    assert len(calls) == 2 and not chunks
    assert [item.code for item in exc.value.findings] == ["age_mismatch"]
    assert _delivery(caplog)["full_rewrites"] == 0


def test_daily_round_preserves_the_story_when_only_headers_are_extra(caplog, monkeypatch):
    caplog.set_level("INFO", logger="diagnostic")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    story = "于谦登上城楼。" + "城外又传来一阵马蹄声。" * 80 + "他站住了。"
    raw = "作为一个AI语言模型，以下是根据你的设定生成的故事。\n" + story + "【状态：精力80，情绪60，知识20】"
    state = _ming_state()
    chunks = []
    review = '{"issues":[],"should_retry":false}'
    with provider((raw, "stop"), (review, "stop"), (json.dumps({"options": _ming_options()}), "stop")) as (gen, requests, _):
        gen.story_gen = StoryGenerator(gen.ai_client, "expert")
        event = gen.generate_round_event(
            player_state=state.model_dump(), character_settings=state.character_settings,
            language="zh", stream_callback=chunks.append, round_number=0, round_context="",
        )
    assert chunks == [event.event_description] == [story] and len(requests) == 3
    assert story in requests[-1][0]["messages"][-1]["content"]
    record = _delivery(caplog)
    assert not record["first_draft_direct"] and not record["full_rewrites"]
    assert record["model_calls"] == 3 and record["semantic_reviews"] == 1 and not record["used_fallback"]
