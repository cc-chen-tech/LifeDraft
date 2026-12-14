"""Daily planner regression tests with real normalization, settlement and prompt building."""

from copy import deepcopy
import json

import pytest

from config.prompts import get_narrative_compression_prompt
from src.ai.daily_scene import (
    _beat,
    _landmarks,
    _risks,
    assign_consequence_ids,
    pending_consequences,
    scene_direction,
)
from src.ai.summary_generator import normalize_narrative_memory
from src.game.daily_timeline import build_daily_timeline

pytestmark = pytest.mark.unit
CAUSE = "把父亲的铜怀表押给房东"


def day(number, **memory):
    return {
        "day_index": number - 1,
        "event_id": f"event-{number}",
        "choice": f"去店里整理第{number}号修理单",
        "postprocessing_status": "complete",
        "postprocessing": {"narrative": {"narrative_memory": memory}},
    }


def risk(effect, person="周芸"):
    return {"cause": CAUSE, "possible_effect": effect, "involved": [person], "status": "pending"}


def plan(days, cast=("周芸", "房东"), language="zh"):
    state = {
        "timeline": build_daily_timeline(start_date="2026-01-01", day_index=len(days)),
        "day_history": days,
    }
    text = scene_direction(state, {}, "陈澄", [{"name": p} for p in cast], [], language)
    return json.loads(text.splitlines()[-1])


@pytest.mark.parametrize("language", ["zh", "en"])
def test_id_survives_reload_closes_one_effect_with_paraphrase_and_never_leaks(language):
    first = day(1, consequences=[risk("周芸找不到怀表"), risk("房东可能转卖怀表", "房东")])
    # Legacy read and new settlement derive identical keys, without rewriting old saves.
    original = deepcopy(first)
    offered = pending_consequences([first])
    assert first == original
    assign_consequence_ids(first, first["postprocessing"]["narrative"])
    assert pending_consequences(json.loads(json.dumps([first]))) == offered
    assert len({row["consequence_id"] for row in offered}) == 2
    source = "周芸已找到了怀表，但还没有赎回。"
    cid = next(r["consequence_id"] for r in offered if r["involved"] == ["周芸"])
    prompt = get_narrative_compression_prompt(source, "离开", language, [], pending_causes=offered)
    assert all(r["consequence_id"] in prompt and r["possible_effect"] in prompt for r in offered)
    assert cid not in json.dumps(plan([first]))
    entry = {
        "cause": CAUSE.replace("给", "给了"),
        "status": "resolved",
        "consequence_id": cid,
        "evidence": "已找到了怀表",
    }
    for invalid in [
        dict(entry, evidence="没出现过的证据"),
        dict(entry, consequence_id="wrong"),
        dict(entry, consequence_id=""),
        dict(entry, status="pending", possible_effect="x"),
    ]:
        assert not normalize_narrative_memory({"consequences": [invalid]}, source, offered)
    closure = normalize_narrative_memory({"consequences": [entry, entry]}, source, offered)
    assert len(closure["consequences"]) == 1
    assert closure["consequences"][0]["cause"] == CAUSE
    assert [r["possible_effect"] for r in plan([first, day(2, **closure)])["open_risks"]] == [
        "房东可能转卖怀表"
    ]
    assert len(plan([first])["open_risks"]) == 2
    other = dict(first, choice="把怀表留下", event_id="other")
    other = deepcopy(other)
    assign_consequence_ids(other, other["postprocessing"]["narrative"])
    assert not normalize_narrative_memory(
        {"consequences": [entry]}, source, pending_consequences([other])
    )


def test_ambiguous_legacy_closure_and_ineligible_actor_do_not_hide_siblings():
    first = day(1, consequences=[risk("会被卖掉", "房东"), risk("找不到怀表")])
    close = day(2, consequences=[{"cause": CAUSE, "status": "resolved"}])
    assert len(plan([first, close])["open_risks"]) == 2
    assert plan([first, close], ("周芸",))["open_risks"][0]["possible_effect"] == "找不到怀表"
    close["postprocessing_status"] = "pending"
    assert len(plan([first, close])["open_risks"]) == 2


def test_referenced_effect_cools_down_and_resolution_list_contains_current_scene_and_oldest():
    days = [day(i, consequences=[dict(risk(f"后果{i}"), cause=f"决定{i}")]) for i in range(1, 20)]
    item = pending_consequences(days, "陈澄面对后果7。")
    assert len(item) == 6
    assert {"决定7", "决定1", "决定19"} <= {r["cause"] for r in item}
    assert all(r["cause"] in {c["cause"] for c in item} for r in plan(days)["open_risks"])
    cid = next(c["consequence_id"] for c in item if c["cause"] == "决定7")
    update = {"status": "continues", "consequence_id": cid, "evidence": "后果7"}
    memory = normalize_narrative_memory({"consequences": [update]}, "他想起后果7", item)
    days.append(dict(day(20, **memory), choice="记住后果7"))
    assert "决定7" not in {r["cause"] for r in plan(days)["open_risks"]}
    days.extend([day(21), day(22), day(23), dict(day(24), choice="提到后果7")])
    assert "决定7" in {r["cause"] for r in plan(days)["open_risks"]}


@pytest.mark.parametrize("step,minimum", [(1, 174), (3, 58), (7, 25)])
def test_672_days_keep_early_risks_in_rotation_with_two_slots(step, minimum):
    pending = []
    returned = set()
    for current in range(8, 673):
        if (current - 8) % step == 0:
            pending.insert(0, {"day": current - 1})
        selected = _risks(pending, current - 1)
        assert len(selected) <= 2 and selected[0] == pending[0]
        if current > 336:
            returned.update(item["day"] for item in selected if item["day"] <= 180)
    assert len(returned) >= minimum and 7 in returned


def test_protagonist_can_relapse_and_pursue_another_goal_after_stability():
    days = []
    for i, change in enumerate(["growth"] * 4 + ["setback", "new_goal", "growth"], 1):
        turn = f"行动{i}"
        item = {"name": "陈澄", "turn": turn, "change": change}
        memory = normalize_narrative_memory({"characters": [item]}, "陈澄" + turn)
        days.append(day(i, **memory))
    assert plan(days[:4])["arc"]["phase"] == "新稳态"
    assert plan(days[:5])["arc"]["phase"] == "挣扎"
    assert plan(days[:6])["arc"]["cycle"] == 2
    assert plan(days)["arc"]["evidence"] == ["行动6", "行动7"]
    assert plan(days, language="en")["arc"]["phase"] == "struggle"
    assert _beat(days[:5], False, [], []) == "quiet"
    assert _beat(days[:5], True, [], []) == "reckoning"
    assert not normalize_narrative_memory({"characters": [item]}, "陈澄没有行动")
    days[4]["postprocessing"]["narrative"]["narrative_memory"]["characters"][0].pop("change")
    assert plan(days[:5])["arc"]["phase"] == "触发"


def test_low_stat_commitments_and_verified_landmarks_displace_routine_chores():
    days = [day(i) for i in range(1, 100)]
    days[6]["choice"] = CAUSE
    marker = {"kind": "promise", "evidence": "以后换我接你回家"}
    assert not normalize_narrative_memory({"landmark": marker}, "无关的文字")
    memory = normalize_narrative_memory({"landmark": marker}, marker["evidence"])
    days[14] = dict(day(15, **memory), choice=marker["evidence"])
    days[1]["effects_applied"] = {"mood": 3}
    assert [r["day"] for r in _landmarks(days)] == [1, 7, 15, 96, 97, 98, 99]
    quiet = [i + 1 for i in range(1, 99) if _beat(days[:i], False, [], []) == "quiet"]
    assert len({i % 5 for i in quiet}) > 1
    assert plan(days) == plan(deepcopy(days))
