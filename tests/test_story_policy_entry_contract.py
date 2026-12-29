"""Exercise observer routing against real services with sampling disabled and forced."""

from __future__ import annotations

import json

import pytest

from src.ai.cache import EventCache
from src.ai.models import GameEvent
from src.game.decisions import process_decision
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from src.game.story_service import StoryService
from tests import test_story_policy_shadow_contract as shadow
from tests.test_story_policy_shadow_contract import (
    _MING,
    _OPTIONS,
    _STATE,
    local_provider,
    observations,
)

shadow_environment = shadow.shadow_environment

pytestmark = [pytest.mark.unit, pytest.mark.timeout(20)]
STORY = "于谦登上城楼。\n\n他伫立着久久没有说话。\n\n城外又传来一阵马蹄声。"
UPDATED = STORY.replace("他伫立着久久没有说话。", "他展开一幅舆图。")
REVIEW = json.dumps({"issues": [], "should_retry": False})
OPTIONS = json.dumps(_OPTIONS)


@pytest.fixture(params=[0, 100])
def observed(request, caplog, monkeypatch):
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", str(request.param))

    def check(phase, expected):
        pairs = observations(caplog, phase)
        assert [(p["entry"], p["old_action"]) for p in pairs] == (expected if request.param else [])
        assert "于谦" not in json.dumps(pairs, ensure_ascii=False)
        for pair in pairs:
            assert set(pair) <= {
                "event",
                "version",
                "entry",
                "phase",
                "language",
                "model",
                "quality",
                "old_action",
                "new_action",
                "dropped",
                "outcome",
                "reason",
                "confidence",
                "severity",
                "evidence_type",
            }
            assert pair["outcome"] == "compared"
        return pairs

    return check


@pytest.mark.parametrize("custom", [False, True])
def test_live_choice_pairs_its_own_prose_and_last_judgment(custom, observed):
    chunks = []
    with local_provider(json.dumps({"story_continuation": STORY}), REVIEW) as (gen, calls):
        text = StoryService(gen).generate_story_continuation(
            "门前",
            "上城楼",
            {},
            _MING,
            player_state=_STATE,
            stream_callback=chunks.append,
            is_custom=custom,
        )
    assert len(calls) == 2 and chunks == [text] == [STORY]
    entry = "custom_choice" if custom else "choice"
    observed("normalize", [(entry, "normalize")])
    observed("quick", [(entry, "accept")])
    observed("review", [(entry, "accept")])


@pytest.mark.parametrize("language", ["zh", "en"])
def test_weekly_length_rejection_precedes_quick_validation_without_extra_calls(
    language, observed, monkeypatch,
):
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "true")
    first = "雨" * 701 + "。" if language == "zh" else "Rain " * 451 + "."
    final = "雨过天晴，城门开了。" if language == "zh" else "The rain stopped."
    chunks = []
    with local_provider(first, final, OPTIONS, quality="fast") as (gen, calls):
        event = gen.generate_event(
            player_state={"week": 1}, language=language, stream_callback=chunks.append,
        )
    assert len(calls) == 3 and chunks == [event.event_description] == [final]
    for pair in observed("length", [("legacy", "reject")]):
        assert (pair["new_action"], pair["reason"]) == ("block", "over_limit")
    observed("quick", [("legacy", "accept")])


def test_weekly_decision_keeps_fallback_and_does_not_count_it_as_a_draft(observed):
    with local_provider(REVIEW, STORY) as (gen, calls):
        values = [
            process_decision(
                PlayerState(**_STATE),
                "城门",
                0,
                _OPTIONS["options"],
                language="zh",
                ai_generator=gen,
            )["result_text"]
            for _ in range(2)
        ]
    assert len(calls) == 2 and values[1] == STORY
    assert values[0] and "should_retry" not in values[0]
    observed("normalize", [("legacy_choice", "reject"), ("legacy_choice", "accept")])


@pytest.mark.parametrize("daily", [False, True])
def test_scheduled_prose_does_not_observe_options_as_a_story(daily, observed):
    state = PlayerState(**(_STATE if daily else {"player_name": "于谦"}))
    replies = [json.dumps({"event_description": body, **_OPTIONS}) for body in (REVIEW, STORY)]
    chunks = []
    with local_provider(*replies) as (gen, calls):
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
        event = engine._generate_scheduled_event(
            [{"description": "登楼", "parties": []}], state, stream_callback=chunks.append
        )
    assert len(calls) == 2 and chunks == [event.event_description] == [STORY]
    observed("normalize", [("scheduled", "reject")])
    observed("quick", [("scheduled", "accept")])


@pytest.mark.parametrize("selection", [False, True])
def test_final_assembled_rewrite_is_the_full_text_even_for_a_selected_span(selection, observed):
    revised = STORY.replace("他伫立着久久没有说话。", "于谦今年三十五岁。")
    response = "<replacement>于谦今年三十五岁。</replacement>" if selection else revised
    chunks = []
    with local_provider(response) as (gen, calls):
        result = gen.rewrite_story_segment(
            STORY,
            "他伫立着久久没有说话。" if selection else STORY,
            "补上年龄",
            _MING,
            "",
            player_state=_STATE,
            stream_callback=chunks.append,
        )
    assert len(calls) == 1 and chunks == [result] == [revised]
    for pair in observed("assembled", [("selection" if selection else "rewrite", "accept")]):
        assert pair["reason"] == "fact" and pair["new_action"] == "block"


def test_cache_revalidation_skips_rejected_drafts_without_an_extra_call(tmp_path, observed):
    cache = EventCache(tmp_path)
    bad = GameEvent(event_description=REVIEW, **_OPTIONS)
    cache.set(_STATE, "zh", bad)
    assert not cache.cache_file.exists()
    key = cache._generate_cache_key(_STATE, "zh")
    cache.cache_file.write_text(json.dumps({key: bad.model_dump()}), encoding="utf-8")
    with local_provider(STORY, OPTIONS) as (gen, calls):
        gen.cache = EventCache(tmp_path)
        first = gen.generate_event(_STATE, "zh")
        second = gen.generate_event(_STATE, "zh")
    assert first.event_description == second.event_description == STORY and len(calls) == 2
    for phase in ("cache_read", "cache_write"):
        observed(phase, [("legacy", "reject"), ("legacy", "accept")])


@pytest.mark.asyncio
async def test_opening_final_gate_and_cached_replay_use_the_actual_same_body(monkeypatch, observed):
    from src.api.routers import character
    from tests.test_opening_singleflight import _events, _request, _wire

    req = _request().model_copy(update={"life_vision": "核对开场与缓存结果"})
    key = character._build_opening_story_cache_key(req)
    try:
        with _wire(monkeypatch, "请点击存档。", STORY) as calls:
            first, second, third = [
                await _events(await character.generate_opening_story(req)) for _ in range(3)
            ]
        assert len(calls) == 2 and first[-1][0] == "error"
        assert second[-1] == third[-1] == ("complete", {"full_story": STORY})
        observed("assembled", [("opening", "reject"), ("opening", "accept")])
        observed("cache_read", [("opening", "accept")])
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)


@pytest.mark.parametrize("entry", ["daily_regenerate", "prefetch"])
@pytest.mark.usefixtures("story_edit_db")
def test_shared_round_can_be_attributed_without_changing_the_source_or_the_next_round(
    entry, observed
):
    from config.feature_flags import set_feature
    from scripts.model_smoke import _create_owned_fixture
    from src.database.singletons import get_game_db
    from src.game.daily_event_revision import regenerate_daily_event_atomically
    from src.game.game_loop import GameLoop
    from src.services.daily_recommended_prefetch import (
        ensure_daily_recommended_prefetch,
        resolve_choice_prefetch_for_game,
    )

    user, game = _create_owned_fixture(language="zh", constraint_level="fast")
    db = get_game_db()
    state = PlayerState(**_STATE, pending_character_introductions=[{}, {}, {}])
    original = GameEvent(
        event_description=STORY,
        event_id="test",
        revision=1,
        story_date=state.timeline["current_date"],
        **_OPTIONS,
    )
    state.current_event_data = original.model_dump()
    assert db.save_game_progress(game, state)
    with local_provider(UPDATED, OPTIONS, STORY, OPTIONS, quality="fast") as (gen, calls):
        loop = GameLoop(language="zh", ai_generator=gen, quality_level="fast")
        try:
            loop.load_game(db.load_saved_game(game, user))
            loop.game_id = game
            if entry == "daily_regenerate":
                event = regenerate_daily_event_atomically(
                    loop, persist_callback=lambda new: db.save_game_progress(game, new)
                )
                assert event.revision == 2
            else:
                set_feature("daily_recommended_prefetch", True)
                set_feature("daily_recommended_tts_prefetch", False)
                pending = []
                task = ensure_daily_recommended_prefetch(
                    game_id=game, game_loop=loop, user_id=user, submitter=pending.append
                )
                assert task and len(pending) == 1
                # Finish this queued generation without scheduling downstream images.
                set_feature("daily_recommended_prefetch", False)
                pending[0]()
                ready = resolve_choice_prefetch_for_game(
                    game_id=game, game_loop=loop, option_index=0
                )
                event = ready.next_event
                assert event and event.story_date == "1421-04-12"
                for phase in ("cache_write", "cache_read"):
                    for pair in observed(phase, [("prefetch", "accept")]):
                        assert pair["language"] == "zh" and pair["quality"] == "fast"
            saved = db.load_saved_game(game, user)
            expected = original if entry == "prefetch" else event
            assert saved["current_event_data"] == expected.model_dump()
            assert event.event_description == UPDATED
            gen.generate_round_event(_STATE, "zh", 0, "", character_settings=_MING)
        finally:
            loop.shutdown()
    assert len(calls) == 4
    for phase in ("quick", "selected"):
        observed(phase, [(entry, "accept"), ("daily", "accept")])


@pytest.mark.usefixtures("story_edit_db")
def test_speculative_story_cache_admission_is_observed_separately_from_read_validation(observed):
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch import (
        _read_cached_event,
        _validate_prefetch_event_date,
    )

    state = PlayerState(**_STATE)
    date = state.timeline["current_date"]
    for body in (REVIEW, STORY):
        event = GameEvent(
            event_description=body, event_id="next", revision=1, story_date=date, **_OPTIONS
        )
        if body == REVIEW:
            with pytest.raises(RuntimeError, match="invalid_body"):
                _validate_prefetch_event_date(state, event)
        else:
            _validate_prefetch_event_date(state, event)
        task = DailyRecommendedPrefetch(event_id="source", next_event_json=event.model_dump())
        candidate, reason = _read_cached_event(
            task, expected_date=date, language="zh", quality_level="expert", history=[]
        )
        if body == REVIEW:
            assert candidate is None and reason == "invalid_payload"
        else:
            assert candidate == event and reason is None
    for phase in ("cache_write", "cache_read"):
        observed(phase, [("prefetch", "reject"), ("prefetch", "accept")])


@pytest.mark.parametrize("entry", ["opening", "choice", "custom_choice"])
def test_rejected_protocol_exits_before_its_next_prose_gate(entry, observed):
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.character_creation import CharacterCreator

    chunks = []
    with local_provider(REVIEW) as (gen, calls):
        with pytest.raises((ValueError, StoryContinuationFailure)):
            if entry == "opening":
                CharacterCreator(gen).generate_opening_story(
                    _MING, "于谦", "登楼", stream_callback=chunks.append
                )
            else:
                StoryService(gen).generate_story_continuation(
                    STORY,
                    "登楼",
                    {},
                    _MING,
                    is_custom=entry == "custom_choice",
                    stream_callback=chunks.append,
                )
    assert len(calls) == 1 and not chunks
    observed("normalize", [(entry, "reject")])
    observed("quick", [])


def test_choice_perspective_retry_is_reported_as_the_gate_actually_handled_it(observed):
    chunks = []
    with local_provider("我登上城楼。", "我听到了马蹄声。") as (gen, calls):
        result = StoryService(gen).generate_story_continuation(
            STORY,
            "登楼",
            {},
            _MING,
            stream_callback=chunks.append,
        )
    assert len(calls) == 2 and chunks == [result] == ["我听到了马蹄声。"]
    observed("quick", [("choice", "reject"), ("choice", "accept")])


def test_final_semantic_pair_uses_the_revision_and_its_judgment(observed):
    from src.game.world_model import WorldModel

    rejection = json.dumps(
        {
            "issues": [
                {
                    "dimension": "geographic",
                    "description": "first-judgment-private",
                    "severity": "CRITICAL",
                    "fix_suggestion": "重查地图",
                }
            ],
            "should_retry": True,
        }
    )
    chunks = []
    with local_provider(STORY, rejection, UPDATED, REVIEW, OPTIONS) as (gen, calls):
        event = gen.generate_round_event(
            _STATE,
            "zh",
            0,
            "",
            character_settings=_MING,
            stream_callback=chunks.append,
            world_model=WorldModel.from_player_state(PlayerState(**_STATE)),
        )
    assert chunks == [event.event_description] == [UPDATED] and len(calls) == 5
    pairs = observed("review", [("daily", "reject"), ("daily", "accept")])
    assert "first-judgment-private" not in json.dumps(pairs)
    observed("selected", [("daily", "accept")])


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize(
    "body,action,reason",
    [
        ("于谦今年二十六岁。", "accept", None),
        ("于谦今年二十五岁。", "block", "fact"),
        ("将军掏出数码相机拍照。", "local_edit", "era_action"),
        ("雨" * 701, "block", "over_limit"),
    ],
    ids=["birthday", "previous-age", "era", "over-limit"],
)
def test_prefetch_compares_the_same_next_day_constraints_across_settlement(
    body, action, reason, observed,
):
    from scripts.model_smoke import _create_owned_fixture
    from src.database.models import DailyRecommendedPrefetch, SessionLocal
    from src.game.game_loop import GameLoop
    from src.game.round.daily_choice_processor import project_daily_choice
    from src.services.daily_recommended_prefetch import (
        _candidate_after_choice, _validate_prefetch_event_date,
        canonical_prefetch_fingerprint, resolve_choice_prefetch_for_game,
    )

    user, game = _create_owned_fixture(language="zh", constraint_level="fast")
    state = PlayerState(**_STATE, next_age_day=2)
    event = GameEvent(event_description=STORY, story_date=state.timeline["current_date"], **_OPTIONS)
    projection = project_daily_choice(state, event, option_index=0).state
    candidate = GameEvent(
        event_description=body, story_date=projection.timeline["current_date"], **_OPTIONS
    )
    with local_provider(quality="fast") as (gen, calls), SessionLocal() as db:
        loop = GameLoop(language="zh", ai_generator=gen, quality_level="fast")
        try:
            loop.game_id, loop.player_state, loop.current_event = game, state, event
            _validate_prefetch_event_date(projection, candidate, owner=loop)
            task = DailyRecommendedPrefetch(
                game_id=game, user_id=user, event_id=event.event_id, revision=event.revision,
                day_index=1, option_index=0, state_fingerprint=canonical_prefetch_fingerprint(state, event),
                next_event_json=candidate.model_dump(), status="story_ready",
            )
            db.add(task)
            db.commit()
            before = resolve_choice_prefetch_for_game(game_id=game, game_loop=loop, option_index=0)
            loop.player_state = projection
            after, error = _candidate_after_choice(task, loop)
        finally:
            loop.shutdown()
    too_long = reason == "over_limit"
    assert before.next_event == after == (None if too_long else candidate)
    assert before.invalid_reason == error == ("story_too_long" if too_long else None)
    assert not calls and state.age == 25 and projection.age == 26
    writes = observed("cache_write", [("prefetch", "accept")])
    reads = observed("cache_read", [("prefetch", "reject" if too_long else "accept")] * 2)
    for gate in writes + reads:
        assert (gate["new_action"], gate.get("reason")) == (action, reason)


@pytest.mark.parametrize("kind", ["unsafe", "length", "option", "date"])
def test_prefetch_never_reports_a_bad_option_or_stale_slot_as_bad_prose(kind, observed):
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch import _read_cached_event

    story = {"unsafe": "请点击存档。", "length": "雪" * 1850}.get(kind, STORY)
    event = GameEvent(
        event_description=story, event_id="next", revision=1, story_date="1421-04-12", **_OPTIONS
    )
    if kind == "option":
        event.options[0].text = "请点击存档。"
    if kind == "date":
        event.story_date = "1421-04-11"
    task = DailyRecommendedPrefetch(event_id="source", next_event_json=event.model_dump())
    candidate, reason = _read_cached_event(
        task, expected_date="1421-04-12", language="zh", quality_level="expert", history=[]
    )
    assert candidate is None and reason
    if kind in ("option", "date"):
        observed("cache_read", [])
    else:
        for pair in observed("cache_read", [("prefetch", "reject")]):
            assert pair["new_action"] in {"local_edit", "block"}


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_shadow_rate_never_changes_payloads_limits_and_callbacks(
    monkeypatch, caplog, language, quality
):
    results = []
    story = STORY if language == "zh" else "They waited for the tide to turn."
    place, action = ("城门", "登楼") if language == "zh" else ("The quay", "Watch the river")
    for rate in (0, 1, 100):
        monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", str(rate))
        chunks = []
        status = []
        with local_provider(story, REVIEW, quality=quality) as (gen, calls):
            text = StoryService(gen, language).generate_story_continuation(
                place,
                action,
                {},
                _MING,
                player_state=_STATE,
                is_custom=True,
                stream_callback=chunks.append,
                status_callback=status.append,
            )
        assert chunks == [text] == [story]
        results.append((calls, chunks, status, text))
        observations(caplog, "quick")
    assert results[0] == results[1] == results[2]


@pytest.mark.parametrize("phase", ["normalize", "length"])
def test_custom_json_only_compares_continuation_field(phase, observed):
    first = REVIEW if phase == "normalize" else "雪" * 2000 + "。"
    replies = [
        json.dumps({"story_continuation": text, "effects": {"mood": 1}}) for text in (first, STORY)
    ]
    with local_provider(*replies) as (gen, calls):
        result = StoryService(gen).generate_custom_choice_result("城门", "登楼", _MING)
    assert result["story_continuation"] == STORY and len(calls) == 2
    observed(phase, [("custom_choice", "reject")])
    observed("quick", [("custom_choice", "accept")])


@pytest.mark.parametrize("inherited", [False, True])
def test_selection_review_and_its_repair_see_the_assembled_story(observed, inherited):
    from src.game.world_model import WorldModel

    suffix = "今天是1421年4月12日。" if inherited else ""
    rejection = json.dumps(
        {
            "issues": [
                {
                    "dimension": "geographic",
                    "description": "查图",
                    "severity": "CRITICAL",
                    "fix_suggestion": "重查地图",
                }
            ],
            "should_retry": True,
        }
    )
    chunks = []
    with local_provider(
        "<replacement>他低头沉吟片刻。</replacement>",
        rejection,
        "<replacement>他展开一幅舆图。</replacement>",
        REVIEW,
    ) as (gen, calls):
        result = gen.rewrite_story_segment(
            STORY + suffix,
            "他伫立着久久没有说话。",
            "写他看地图",
            _MING,
            "",
            world_model=WorldModel.from_player_state(PlayerState(**_STATE)),
            player_state=_STATE,
            stream_callback=chunks.append,
        )
    assert chunks == [result] == [UPDATED + suffix] and len(calls) == 4
    pairs = observed("quick", [("selection", "accept")] * 2)
    pairs += observed("review", [("selection", "reject"), ("selection", "accept")])
    pairs += observed("assembled", [("selection", "accept")])
    if inherited:
        assert all((p["new_action"], p["reason"]) == ("warn", "fact") for p in pairs)


@pytest.mark.parametrize("language", ["zh", "en"])
def test_preset_milestone_is_not_reported_as_a_model_draft(language, observed):
    with local_provider() as (gen, calls):
        event = gen.generate_event({"week": 20}, language, week=20)
    assert event.event_description and event.options and calls == []
    observed("quick", [])
    for pair in observed("selected", [("preset", "accept")]):
        assert pair["model"] == "other" and pair["language"] == language


def test_english_smoke_records_the_fixture_gate_without_mutating_retries_or_requests(observed):
    from scripts.model_smoke import _generate_english_fixture

    opening = (
        "At dusk the traveler discovered a sealed observatory beyond the bend in the road. "
        "He followed the silent path until he could touch the old door. "
        "A single thread of light was slipping through the crack beneath it. "
        "From inside came a soft rustle like paper falling to the floor. "
        "He knocked twice and waited with one hand on the latch."
    )
    continuation = "The door creaked. He stepped across the threshold."
    retries = []
    with local_provider("Wrong opening.", opening, continuation) as (gen, calls):
        result = _generate_english_fixture(gen, retries)
        following = _generate_english_fixture(gen, retries, story=result)
    assert result == opening and following == continuation
    assert retries == ["opening_topic"]
    assert [call["max_tokens"] for call in calls] == [512, 512, 256]
    observed(
        "fixture",
        [
            ("smoke_opening", "reject"),
            ("smoke_opening", "accept"),
            ("smoke_continuation", "accept"),
        ],
    )


@pytest.mark.parametrize("selection", [False, True])
@pytest.mark.parametrize("before,after,action", [
    ("于谦今年三十五岁！", "于谦今年35岁。", "warn"),
    ("今天是1421年4月12日。", "今天是1421年04月12日。", "warn"),
    ("他收起照片。于谦今年三十五岁。", "他推开窗。于谦今年三十五岁。", "warn"),
    ("他看着远方。", "他翻开〈前言。于谦今年三十五岁。后记。〉。", "warn"),
    ("于谦今年三十五岁。", "于谦今年三十五岁。于谦今年35岁。", "block"),
    ("于谦今年三十五岁。", "于谦今年三十五岁。今天是1421年4月12日。", "block"),
])
def test_edit_shadow_attributes_the_claim_before_recommending_a_block(
    selection, before, after, action, observed,
):
    target = "他伫立着久久没有说话。"
    lead = (
        "于谦拎着灯笼沿着石阶慢慢向上走去。守门人把一封信送到他的手里，信封上沾着许多雨水。"
        "他用衣袖拭去灯罩上的水珠，借着微弱的灯光辨认信封上的字迹。"
        "守门人回头朝门外看了一眼，风把云层吹散，东边的天际露出一线晨光。"
    )
    original = STORY.replace(target, lead + before)
    revised = STORY.replace(target, lead + after)
    reply = "<replacement>" + lead + after + "</replacement>" if selection else revised
    chunks = []
    with local_provider(reply) as (gen, calls):
        result = gen.rewrite_story_segment(
            original, lead + before if selection else original, "润色", _MING, "",
            player_state=_STATE, stream_callback=chunks.append,
        )
    assert len(calls) == 1 and chunks == [result] == [revised]
    for phase in ("quick", "assembled"):
        for pair in observed(phase, [("selection" if selection else "rewrite", "accept")]):
            assert (pair["new_action"], pair["reason"]) == (action, "fact")


def test_safe_first_day_template_never_claims_to_be_model_output(monkeypatch, observed):
    from src.game.daily_timeline import build_daily_timeline

    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    bad = "于谦端起一杯拿铁，却未考虑远方。\n\n他打算先休息。"
    state = dict(_STATE, timeline=build_daily_timeline(start_date="1421-04-10", day_index=0))
    chunks = []
    with local_provider(bad, bad, quality="fast") as (gen, calls):
        event = gen.generate_round_event(
            state,
            "zh",
            0,
            "",
            character_settings=_MING,
            stream_callback=chunks.append,
        )
    assert len(calls) == 2 and chunks == [event.event_description] and chunks != [bad]
    assert event.delivery_notice.code == "SAFE_FIRST_DAY_FALLBACK"
    for pair in observed("selected", [("safe_first_day", "accept")]):
        assert pair["model"] == "other"


@pytest.mark.parametrize("text,warning", [
    ("点击存档按钮", True),
    ("点击 『存档』 按钮", True),
    ("他说，点击《存档》按钮", False),
    ("他念出“点击存档按钮”", False),
    ("Click End Turn to continue.", True),
    ("Press the Save button on the recorder", False),
])
def test_option_shadow_compares_one_final_set_without_changing_choices(text, warning, observed):
    choices = json.loads(OPTIONS)["options"]
    choices[2]["text"] = text
    with local_provider(json.dumps({"options": choices[:2]}), json.dumps({"options": choices[2:]})) as (
        generator, calls
    ):
        event = generator.generate_options_only(STORY, player_state=_STATE)
        assert [choice.text for choice in event.options] == [choice["text"] for choice in choices]
        assert len(calls) == 2 and event.event_description == STORY
    for pair in observed("options", [("daily", "accept")]):
        assert pair["new_action"] == ("warn" if warning else "accept")
        assert pair.get("reason") == ("game_control" if warning else None)
        assert text not in json.dumps(pair, ensure_ascii=False)
