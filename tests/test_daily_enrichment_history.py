"""A retry must see the branch as it stood before the target day's extraction."""

from copy import deepcopy

import pytest

from config.feature_flags import FEATURE_DEFAULTS, reset_features, set_feature
from config.prompts import get_narrative_compression_prompt, get_world_extraction_prompt
from src.game import daily_enrichment
from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state
from src.game.game_loop import GameLoop
from src.game.narrative_manager import NarrativeManager
from src.game.state import PlayerState
from src.services.entity_recognition_history import build_entity_recognition_history

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def enable_history():
    set_feature("daily_enrichment_history", True)
    yield
    reset_features()


def day(index, story, **extra):
    return {
        "day_index": index,
        "event_id": f"d-{index}",
        "revision": 1,
        "event_description": story,
        "choice": "等一等",
        "postprocessing_status": "pending",
        **extra,
    }


def player(index, history):
    return PlayerState(
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-02-01", day_index=index),
        day_history=history,
    )


def enrich(state, record, changes, **world):
    daily_enrichment.apply_daily_enrichment(
        state,
        record,
        {"storyline_updates": changes, "summary": record["event_description"]},
        world,
        {},
    )
    record["postprocessing_status"] = "complete"


@pytest.mark.parametrize("language", ["zh", "en"])
def test_reloaded_retry_restores_continued_and_later_closed_threads_without_future_inputs(language):
    opening, progress, target, later = [
        day(i, s)
        for i, s in enumerate(
            ("寻找邮票和名册", "邮票露出一角", "买了两棵白菜", "带来鹦鹉邮戳，找到名册")
        )
    ]
    state = player(4, [opening, progress, target, later])
    enrich(state, opening, [{"action": "new", "description": s} for s in ("寻找邮票", "寻找名册")])
    stamp, book = [t["storyline_id"] for t in state.pending_storylines]
    enrich(
        state,
        progress,
        [{"action": "continues", "storyline_id": stamp, "description": "邮票露出一角"}],
        fact_updates=[{"action": "new", "subject": "车站", "fact": "火车晚点"}],
        habit_updates=[{"action": "new", "character": "阿何", "habit": "每天记账"}],
    )
    target["postprocessing_status"] = "failed"
    enrich(
        state,
        later,
        [
            {"action": "continues", "storyline_id": stamp, "description": "鹦鹉邮戳"},
            {"action": "resolved", "storyline_id": book, "description": "找到名册"},
            {"action": "new", "description": "缺一把锁"},
        ],
        fact_updates=[{"action": "update", "subject": "车站", "fact": "火车停运"}],
        habit_updates=[
            {
                "action": "change",
                "character": "阿何",
                "old_habit": "每天记账",
                "new_habit": "折纸鹤",
            }
        ],
    )
    state.current_event_data = {"event_description": "预生成正文"}
    state.items["次日才有的物品"] = {}
    state = PlayerState.from_dict(state.to_dict())
    before = state.to_dict()
    view = daily_enrichment.daily_extraction_state(state, state.day_history[2])
    threads = NarrativeManager.daily_storyline_snapshot(view)
    assert [(t["storyline_id"], t["description"]) for t in threads] == [
        (stamp, "邮票露出一角"),
        (book, "寻找名册"),
    ]
    args = (target["event_description"], target["choice"], language)
    narrative = get_narrative_compression_prompt(*args, threads)
    world = get_world_extraction_prompt(*args, view.established_facts, view.character_habits)
    assert all(t in narrative for t in (stamp, book, "买了两棵白菜"))
    assert "火车晚点" in world and "每天记账" in world
    assert all(t not in narrative + world for t in ("鹦鹉邮戳", "缺一把锁", "火车停运", "折纸鹤"))
    assert [d["day_index"] for d in build_entity_recognition_history(view)] == [0, 1, 2]
    assert "次日才有的物品" not in view.items
    assert state.to_dict() == before


def test_old_replay_uses_the_original_week_and_only_receipts_already_applied():
    first, lost, target = day(0, "旧事"), day(1, "未保存完成"), day(2, "等消息")
    state = player(190, [target, lost, first])
    for row in (first, lost):
        enrich(state, row, [{"action": "new", "description": row["event_description"]}])
    lost["postprocessing_status"] = "failed"
    view = daily_enrichment.daily_extraction_state(state, target)
    assert [t["description"] for t in view.pending_storylines] == ["旧事", "未保存完成"]
    del lost["postprocessing"]["entities_materialized"]
    view = daily_enrichment.daily_extraction_state(state, target)
    assert [t["description"] for t in view.pending_storylines] == ["旧事"]


def test_invalid_and_ambiguous_native_drafts_never_enter_an_earlier_request():
    valid, ambiguous, target = day(0, "已选"), day(1, "冲突稿一"), day(2, "今天")
    stale = day(0, "被改写的稿件", status="superseded")
    conflict = day(1, "冲突稿二", revision=2)
    state = player(3, [stale, valid, ambiguous, conflict, target])
    for row in (stale, valid, ambiguous, conflict):
        enrich(state, row, [{"action": "new", "description": row["event_description"]}])
    view = daily_enrichment.daily_extraction_state(state, target)
    assert [t["description"] for t in view.pending_storylines] == ["已选"]
    assert [d["event_description"] for d in build_entity_recognition_history(view)] == [
        "已选",
        "今天",
    ]


def test_bad_world_receipt_does_not_block_valid_prior_threads_or_restore_unrelated_drafts():
    old, target, future = day(0, "旧章"), day(1, "补算"), day(2, "后事")
    state = player(3, [old, target, future])
    enrich(state, old, [{"action": "new", "description": "有封来信"}])
    old["postprocessing"]["world"] = {
        "fact_updates": [None, {"action": "new", "subject": 3, "fact": "残缺"}],
        "habit_updates": "残缺",
    }
    view = daily_enrichment.daily_extraction_state(state, target)
    assert [t["description"] for t in view.pending_storylines] == ["有封来信"]
    assert not view.established_facts and not view.character_habits
    assert [d["day_index"] for d in view.day_history] == [0, 1]


def test_first_native_settlement_keeps_migrated_baseline_without_the_next_prefetched_day():
    legacy = migrate_legacy_state(
        {
            "pending_storylines": [{"description": "旧钥匙"}],
            "established_facts": [{"subject": "店铺", "fact": "仍在营业"}],
            "round_history": [
                {"week": 0, "round": 0, "event_description": s} for s in ("第一场", "第二场")
            ],
        }
    )
    state = PlayerState.from_dict(legacy)
    state.timeline = build_daily_timeline(start_date=legacy["timeline"]["start_date"], day_index=2)
    current = day(1, "首次日制选择")
    state.day_history.append(current)
    state.current_event_data = {"event_description": "预生成正文"}
    view = daily_enrichment.daily_extraction_state(state, current)
    assert NarrativeManager.daily_storyline_snapshot(
        view
    ) == NarrativeManager.daily_storyline_snapshot(state)
    assert view.established_facts[0]["fact"] == "仍在营业"
    assert [r["event_description"] for r in build_entity_recognition_history(view)] == [
        "第一场",
        "第二场",
        "首次日制选择",
    ]


def test_next_settlement_cannot_change_inputs_already_taken_for_the_latest_day():
    past, today = day(0, "旧印章"), day(1, "等回信")
    state = player(2, [past, today])
    enrich(
        state,
        past,
        [{"action": "new", "description": "邮局还没开门"}],
        fact_updates=[{"action": "new", "subject": "邮局", "fact": "仍关门"}],
    )
    state.items["印章"] = {}
    view = daily_enrichment.daily_extraction_state(state, today)
    past["event_description"] = "别的故事"
    state.pending_storylines[0]["description"] = "已开门"
    state.established_facts[0]["fact"] = "开门了"
    state.items["别的物品"] = {}
    assert view.pending_storylines[0]["description"] == "邮局还没开门"
    assert view.established_facts[0]["fact"] == "仍关门"
    assert list(view.items) == ["印章"]
    assert build_entity_recognition_history(view)[0]["event_description"] == "旧印章"


def test_retry_rejects_other_branches_and_cannot_reuse_a_later_thread_after_rewind():
    prior, today = day(0, "约好等信"), day(1, "还在等")
    state = player(2, [prior, today])
    enrich(state, prior, [{"action": "new", "description": "约好等信"}])
    state.pending_storylines[0].update(description="三天后来信", last_mentioned_day=3)
    view = daily_enrichment.daily_extraction_state(state, today)
    assert view.pending_storylines[0]["description"] == "约好等信"
    prior["save_branch"] = "other"
    state.save_branch = "local"
    view = daily_enrichment.daily_extraction_state(state, today)
    assert not view.pending_storylines
    assert [d["day_index"] for d in view.day_history] == [1]


def test_disabled_and_weekly_saves_keep_the_old_recovery_queue():
    assert FEATURE_DEFAULTS.get("daily_enrichment_history") is False
    old = day(0, "退回的选择", status="retracted")
    current = day(1, "当前")
    state = player(2, [old, current])
    assert list(GameLoop._pending_daily_work(state)) == ["d-1"]
    weekly = PlayerState(day_history=deepcopy(state.day_history))
    assert list(GameLoop._pending_daily_work(weekly)) == ["d-0", "d-1"]
    set_feature("daily_enrichment_history", False)
    assert list(GameLoop._pending_daily_work(state)) == ["d-0", "d-1"]


@pytest.mark.parametrize("mode", ["off", "weekly", "daily"])
def test_only_opted_in_workers_capture_branch_and_entity_inputs(mode):
    state = player(2, [day(0, "首日"), day(1, "次日")]) if mode != "weekly" else PlayerState()
    state.save_branch = "before"
    replacement = PlayerState(save_branch="after")
    if mode == "off":
        set_feature("daily_enrichment_history", False)
    branch = daily_enrichment.enrichment_branch(state)
    state.save_branch = "after"
    if mode == "daily":
        assert branch == "before" and branch != daily_enrichment.enrichment_branch(state)
        assert daily_enrichment.entity_recognition_source(state, replacement) is state
        assert daily_enrichment.entity_recognition_source(state, None) is state
    else:
        assert branch is None and daily_enrichment.enrichment_branch(state) is None
        assert daily_enrichment.entity_recognition_source(state, replacement) is replacement
        assert daily_enrichment.entity_recognition_source(state, None) is None
