"""Imported prose goes through the real game model, choice and persistence boundaries."""

import json
from unittest.mock import Mock

import pytest


@pytest.fixture(autouse=True)
def daily():
    from config.feature_flags import get_feature, set_feature

    old = get_feature("daily_timeline_v2")
    set_feature("daily_timeline_v2", True)
    yield
    set_feature("daily_timeline_v2", old)


def manuscript():
    from src.services.story_import.source import Chapter

    return [
        Chapter("第一章 渡口", "父亲失踪那年，我还在回水渡卖票。\n\n阿禾，是谁在喊我？"),
        Chapter("第二章 最后一班", "我把船票夹进了账本。\n\n周叔说：“明天有人来收钥匙，"),
    ]


def profile():
    return dict(
        player_name="阿禾",
        life_vision="找回父亲",
        perspective="first",
        gender="女",
        occupation="售票员",
        appearance="穿着灰蓝工作服",
        story_origin=dict(
            start_date="2004-06-19",
            starting_age=26,
            era_description="小镇靠客渡过河",
            life_stage_description="接班的年轻人",
            world_context="雨夜即将停航",
        ),
        family="父亲失踪",
        traits=dict(
            personality="念旧",
            abilities="认票",
            strengths="细心",
            weaknesses="不肯言明",
            interests="旧物",
            traits_description="会记住每个乘客",
        ),
        world=dict(
            world_description="小镇渡口",
            technology_level="纸票",
            social_system="班次交接",
            economy="渡船收费",
        ),
        people=[
            dict(
                name="周叔",
                role="交接人",
                relationship="同事",
                personality="寡言",
                background="提醒阿禾交接",
                appearance="穿胶鞋",
                family=False,
            ),
            dict(
                name="父亲",
                role="爸爸",
                relationship="失踪",
                personality="开朗",
                background="阿禾的父亲",
                appearance="粗布衫",
                family=True,
            ),
        ],
        places=[dict(name="回水渡", description="铁闸旁的旧渡口")],
        items=[dict(name="船票", description="夹进了账本")],
        memory="父亲失踪，阿禾收好船票。",
        threads="有人要来收钥匙，身份不明。",
        scene="周叔在回水渡正要警告阿禾。",
        style="简短，有生活细节。",
    )


def generated():
    return dict(
        text="你可千万别给他。”我把手搭在门闩上，问他是不是见过父亲。\n\n"
        "闸外传来一声轻咳。周叔把手电拧暗了，微光依次照过四枚钉子，在最旧的那枚上停了停。"
        "我小时候常坐在这扇门边，看父亲用一把薄刃刀挑出钉子缝里的泥。他总说里头藏着一张更老的票。"
        "我蹲下来，贴着门缝去看。果然有半截红纸露了出来。",
        options=[
            dict(text="请周叔帮我照着那枚钉子", likely_choice=True, mood=1),
            dict(text="绕到门外认一认来人", likely_choice=False, energy=-1),
        ],
    )


def fake_provider(*, system_prompt, user_prompt, **kwargs):
    data = json.loads(user_prompt)
    if "sections" in data:
        return dict(
            profile=profile(),
            notes=[
                dict(id=s["id"], summary="回水渡的夜晚", end=s["text"][-12:])
                for s in data["sections"]
            ],
        )
    return generated()


def test_two_phase_reader_history_then_playable_continuation():
    from src.game.daily_generation_intent import is_complete_daily_event, saved_daily_story
    from src.game.game_loop import GameLoop
    from src.game.state import PlayerState
    from src.services.story_import.narrative import analyze, write_opening

    client = Mock()
    client.call_json.side_effect = fake_provider
    chapters = manuscript()
    draft = analyze(chapters, client=client, pdf=True)
    assert client.call_json.call_count == 1
    assert draft["chapters"][1]["text"] == chapters[1].text
    assert draft["settings"]["age"]["birth_year"] == 1978
    assert draft["settings"]["family"]["family_members"][0]["name"] == "父亲"
    assert draft["settings"]["traits"]["personality"] == "念旧"
    assert draft["settings"]["world"]["technology_level"] == "纸票"
    saved = write_opening(json.loads(json.dumps(draft)), client=client)
    assert client.call_json.call_count == 2
    request = json.loads(client.call_json.call_args.kwargs["user_prompt"])
    assert request["profile"]["player_name"] == "阿禾"
    assert request["ending"].endswith(chapters[-1].text)
    assert saved["player_name"] == "阿禾"
    assert set(saved["landmarks"]) == {"回水渡"}
    assert set(saved["items"]) == {"船票"}
    assert {"周叔", "父亲"} <= set(saved["characters"])
    assert saved["day_history"] == [] and saved["timeline"]["day_index"] == 0
    assert chapters[0].text not in json.dumps(saved, ensure_ascii=False)
    reloaded = PlayerState.from_dict(saved)
    assert reloaded.prior_narrative["perspective"] == "first"
    assert "父亲失踪" in reloaded.to_prompt_context()["prior_narrative"]["memory"]
    assert saved_daily_story(reloaded)
    game = GameLoop(language="zh")
    game.load_game(saved)
    event = game.current_event
    assert is_complete_daily_event(event)
    assert event.story_date == "2004-06-19"
    assert event.event_description.startswith("周叔说：“明天有人来收钥匙，你可千万别给他。”")
    assert event.event_description.count("明天有人来收钥匙") == 1
    assert sum(bool(opt.likely_choice) for opt in event.options) == 1

    from config.prompts.story_prompts import build_daily_story_mode_constraint
    from src.ai.daily_opening import validate_daily_first_opening
    from src.ai.harness.validators import validate_third_person
    from src.ai.quick_validator import quick_validate_story

    context = reloaded.to_prompt_context()
    opening = build_daily_story_mode_constraint(context, saved["character_settings"], "zh")
    assert "第一人称" in opening and "首日人物开场" not in opening
    assert "周叔在回水渡" in opening and "明天有人来收钥匙" in opening
    assert "daily_opening_missing_protagonist" not in validate_daily_first_opening(
        event.event_description, context, saved["character_settings"], "zh"
    )
    context["timeline"]["day_index"] = 1
    later = build_daily_story_mode_constraint(context, saved["character_settings"], "zh")
    assert "第一人称" in later and "父亲失踪" in later and "身份不明" in later
    assert "周叔在回水渡正要警告" not in later
    paragraph = "我把门推开。我抬起头。我看了看手里的船票。我走向父亲。"
    assert not validate_third_person(paragraph, {})[0]
    assert validate_third_person(paragraph, {"perspective": "first"})[0]
    assert any("第一人称" in issue for issue in quick_validate_story(paragraph).issues)
    assert not any(
        "第一人称" in issue for issue in quick_validate_story(paragraph, perspective="first").issues
    )


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_imported_voice_survives_all_mandatory_writing_rules(language, quality):
    from config.prompts.story_prompts import get_round_event_prompt, get_story_only_prompt
    from src.game.daily_timeline import build_daily_timeline

    prior = {"memory": "The last boat", "perspective": "first"}
    state = {
        "prior_narrative": prior,
        "player_name": "Ana",
        "timeline_version": 2,
        "week": 0,
        "timeline": build_daily_timeline(start_date="2004-06-19", day_index=1),
    }
    prompts = [
        get_round_event_prompt(state, language, 1, "", quality_level=quality),
        get_story_only_prompt(state, language, quality_level=quality),
    ]
    for prompt in prompts:
        assert (
            "第三人称" not in prompt
            and "third person" not in prompt
            and "third-person" not in prompt
        )
        assert ("第一人称" if language == "zh" else "first-person") in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("voice", ["first", "second"])
def test_immediate_and_custom_choice_keep_original_narrator(language, voice):
    from config.prompts.story_prompts import (
        get_custom_choice_result_prompt,
        get_result_generation_prompt,
        get_round_event_prompt,
        get_story_only_prompt,
    )
    from src.game.prior_narrative import narrative_person

    state = {
        "player_name": "Ana",
        "prior_narrative": {
            "memory": "The last boat",
            "perspective": voice,
            "carry": "old unfinished line",
        },
    }
    result = get_result_generation_prompt("The bell rang.", "Stop", {}, language, player_state=state)
    custom = get_custom_choice_result_prompt({}, state, language)
    for prompt in (result, custom):
        assert narrative_person(voice, language) in prompt
        assert all(rule not in prompt for rule in ("第三人称", "third person", "third-person"))
    for context in (
        result,
        get_round_event_prompt(state, language, 1, ""),
        get_story_only_prompt(state, language),
    ):
        assert "The last boat" in context
        assert "old unfinished line" not in context


@pytest.mark.parametrize("partial", [False, True])
def test_first_person_rewrite_keeps_the_original_voice_and_does_not_reject_it(partial):
    from src.ai.story_rewriter import StoryRewriter

    original = "我拆开那封信。我拉开门。我走到岸边。我从口袋里摸出了船票。"
    edited = "我收好那封信。我拉开门。我走到岸边。我从口袋里摸出了船票。"
    client = Mock()
    client.call.return_value = "<replacement>收好</replacement>" if partial else edited
    rewritten = StoryRewriter(client).rewrite_story_segment(
        original,
        "拆开" if partial else original,
        "把拆开改为收好",
        {},
        "那封信还在我手里。",
        language="zh",
        player_state={"prior_narrative": {"perspective": "first", "memory": "回水渡"}},
    )
    assert rewritten == edited and client.call.call_count == 1
    prompt = client.call.call_args.kwargs["user_prompt"]
    assert "第一人称" in prompt and "第三人称" not in prompt


def test_unfinished_pdf_only_moves_the_last_sentence_even_when_typeset_on_one_line():
    from src.services.story_import.narrative import analyze
    from src.services.story_import.source import Chapter

    client = Mock()
    client.call_json.side_effect = fake_provider
    before = "我收好父亲留下的船票。周叔看了我一眼。"
    line = "周叔说：“明天有人来收钥匙，"
    draft = analyze([Chapter("渡口", before + line)], client=client, pdf=True)
    assert draft["carry"] == line
    assert draft["chapters"][0]["text"] == before + line


def test_no_future_request_and_every_segment_read_even_in_long_chapter():
    from src.services.story_import.narrative import analyze
    from src.services.story_import.source import Chapter

    client = Mock()
    client.call_json.side_effect = fake_provider
    text = manuscript()[0].text + ("旧报纸里压着一张船票。\n\n" * 4200) + manuscript()[1].text
    analyzed = analyze([Chapter("旧纸", text)], client=client, pdf=False)
    assert analyzed["chapters"][0]["text"] == text
    calls = [json.loads(call.kwargs["user_prompt"]) for call in client.call_json.call_args_list]
    assert len(calls) > 1
    assert calls[-1]["previous"]["memory"] == profile()["memory"]
    assert "".join(part["text"] for c in calls for part in c["sections"]) == text
    assert analyzed["carry"] == ""


def test_smoke_does_not_count_an_offline_or_truncated_answer_as_model_delivery():
    from scripts.model_smoke import _run_story_import_check
    from src.observability.request_context import current_request_context

    collector = Mock(events=[])
    generator = Mock()
    generator.ai_client.call_json.side_effect = fake_provider
    with pytest.raises(RuntimeError, match="import_provider"):
        _run_story_import_check(generator, collector)

    def narrated(**kwargs):
        collector.events.append(
            {
                "phase": "provider",
                "operation_id": current_request_context().operation_id,
                "outcome": "success",
                "finish_reason": "stop",
            }
        )
        return fake_provider(**kwargs)

    generator.ai_client.call_json.side_effect = narrated
    evidence = _run_story_import_check(generator, collector)
    assert evidence["provider_calls"] == 2 and evidence["chapters"] == 2
    assert "阿禾" not in str(evidence)


def test_only_unique_grounded_cast_and_locations_are_scheduled():
    from src.services.story_import.narrative import analyze

    def marked(**kwargs):
        result = fake_provider(**kwargs)
        p = result["profile"]
        p["people"] += [{**p["people"][0], "name": name} for name in ("周叔", "阿禾", "某路人")]
        p["places"].append(dict(name="不存在的广场", description="臆测"))
        return result

    client = Mock()
    client.call_json.side_effect = marked
    result = analyze(manuscript(), client=client, pdf=True)
    assert [p["name"] for p in result["profile"]["people"]] == ["周叔", "父亲"]
    assert [p["name"] for p in result["profile"]["places"]] == ["回水渡"]


@pytest.mark.parametrize(
    "reason", ["missing", "invented", "partial", "broken_reply", "replay", "menu"]
)
def test_unverified_analysis_or_story_does_not_get_a_fallback_game(reason):
    from src.services.story_import.narrative import analyze, write_opening
    from src.services.story_import.source import ImportProblem

    client = Mock()

    def call(**kwargs):
        data = fake_provider(**kwargs)
        if "notes" in data:
            if reason == "missing":
                data["notes"].pop(0)
            if reason == "invented":
                data["notes"][1]["end"] = "来人是小王。"
            if reason == "partial":
                del data["profile"]["traits"]
        elif reason == "broken_reply":
            return None
        elif reason == "replay":
            data["text"] = manuscript()[-1].text + data["text"]
        elif reason == "menu":
            data["options"][1]["likely_choice"] = True
        return data

    client.call_json.side_effect = call
    with pytest.raises(ImportProblem):
        draft = analyze(manuscript(), client=client, pdf=True)
        write_opening(draft, client=client)
    if reason in ("missing", "invented", "partial"):
        assert all(
            "sections" in json.loads(c.kwargs["user_prompt"])
            for c in client.call_json.call_args_list
        )
