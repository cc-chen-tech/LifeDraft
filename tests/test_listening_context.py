"""Exercise the listening writer and its existing reviewer through the real client."""

import json
from copy import deepcopy

import pytest

from config.feature_flags import set_feature
from src.ai.budgets import GenerationCallTracker, resolve_daily_round_budget
from src.game.world_projection_resolver import _tail_record
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit
_CHOICE = "和店主一起拆开封条，当场验收怀表"
_TERMS = "店主把钥匙交给林岚：“明天我们一起拆开封条，当场验收怀表。”"
_END = "她取了伞，拐过两个街口，推门进去，坐在靠窗的位置上。"
_STORY = "林岚和店主一同拆开封条。怀表的指针又动了。她把怀表推到柜台另一边，店主却把收据撕成了两半。"
_REVIEW = json.dumps({"issues": [], "should_retry": False})
_OPTIONS = json.dumps({"options": [
    {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
    for i, text in enumerate(("当面追问店主", "带走撕破的收据", "请求重新开票"))
]}, ensure_ascii=False)


def _stamp(day):
    from src.game.world_projection_schema import compute_projection_source_hash

    day["revision"] = 1
    day["options"] = [{"text": day["choice"]}]
    day["world_projection_identity"] = {
        "event_id": day["event_id"], "revision": 1, "day_index": day["day_index"],
        "source_hash": compute_projection_source_hash(day["event_description"], day["options"]),
    }


def _archive():
    result = []
    for i in range(6):
        summary = f"第{i + 1}次到店，店主这才交代了寄修单上多出签名的缘故。"
        paragraphs = [f"第{i + 1}天，等到日头西斜，店主还在打电话。"] + [
            f"门外的雨下得越来越密。第{k}辆车过去，林岚往后退了一步，继续等消息。" for k in range(29)
        ] + ["女客不肯离开。", _TERMS, "林岚收下钥匙。", "店主收了钱。", _END]
        result.append(dict(
            day_index=i, event_id=f"accepted-{i}", choice=_CHOICE if i == 5 else "去店里问清签名",
            event_description="\n\n".join(paragraphs), effects_applied={}, summary=summary,
            postprocessing_status="complete", postprocessing={"narrative": {"summary": summary}},
        ))
        _stamp(result[-1])
    return result


def _set_tail(args, days):
    tail = "\n".join("[RECENT_EVENT]\n" + _tail_record(day) for day in days[-4:])
    args["world_model"].canonical_tail = tail
    args["round_context"] = "保留这条额外的世界信息。\n\n" + tail


@pytest.mark.parametrize("quality", ["expert", "master", "fast"])
def test_writer_and_review_share_yesterday_without_exposing_notes_to_review(quality):
    responses = [_STORY, _OPTIONS] if quality == "fast" else [_STORY, _REVIEW, _OPTIONS]
    with round_settings(), round_transport(*responses, day=6, quality=quality) as session:
        generate, args, _, requests, chunks = session
        for flag in ("daily_choice_payoff", "daily_listening_length", "daily_story_evidence", "daily_enrichment_history"):
            set_feature(flag, True)
        set_feature("daily_listening_guide", True)
        set_feature("daily_world_projection_v1", True)
        days = _archive()
        state = args["player_state"]
        state.update(day_history=days, daily_chapter_length="listen")
        _set_tail(args, days)
        args["generation_tracker"] = GenerationCallTracker(resolve_daily_round_budget(state, quality, "zh"))
        original = deepcopy(days)
        event = generate(**args)
    assert days == original and chunks == [event.event_description] and len(requests) == len(responses)
    writer = requests[0]["messages"][1]["content"]
    assert "保留这条额外的世界信息" in writer and _TERMS in writer and _CHOICE in writer
    if quality == "fast":
        assert days[-1]["event_description"] in writer
        return
    yesterday = json.dumps(days[-1]["event_description"], ensure_ascii=False)
    assert writer.count(yesterday) == 1 and days[-2]["summary"] in writer
    assert days[-2]["event_description"] not in writer
    assert "昨日完整故事" not in writer and "昨日原文结束" in writer
    review = requests[1]["messages"][1]["content"]
    assert yesterday in review and _TERMS in review
    assert all(_TERMS not in call["messages"][0]["content"] for call in requests)
    assert _STORY in requests[-1]["messages"][1]["content"]


def _context(days, *, window=4, disable=None, hints="", trailer="", projection=None, planning=""):
    from types import SimpleNamespace
    from src.ai.listening_context import listening_context

    shown = [{key: value for key, value in row.items() if key != "choice_option_index"} for row in days[-window:]]
    tail = "\n".join("[RECENT_EVENT]\n" + _tail_record(day) for day in shown)
    state = {"timeline": {"version": 2, "day_index": len(days)}, "day_history": days}
    state["world_projection_state"] = projection
    with round_settings():
        for flag in ("daily_choice_payoff", "daily_story_evidence", "daily_enrichment_history"):
            set_feature(flag, True)
        set_feature("daily_listening_guide", True)
        set_feature("daily_world_projection_v1", True)
        if disable:
            set_feature(disable, False)
        from src.game.world_constraint_freshness import author_context

        world = SimpleNamespace(canonical_tail=tail, soft_context=hints)
        full = "保留前缀。\n\n" + author_context(world) + trailer
        ref = listening_context(state, full, world)
        if ref and ref.fits(full + planning, ref.background + ref.references + ref.yesterday):
            return ref
        return None


def test_writer_and_reviewer_see_both_the_original_terms_and_the_later_change():
    days = _archive()
    update = "店主摇头：“上午不开门，改到下午五点吧。”\n\n林岚说：“好，就五点。”"
    days[-1]["event_description"] += "\n\n双方都没出声。\n\n" + update
    _stamp(days[-1])
    ref = _context(days)
    assert ref
    story = json.dumps(days[-1]["event_description"], ensure_ascii=False)
    assert ref.yesterday == story and story in ref.review_context("所选行动")


@pytest.mark.parametrize("replacement", ["", "这一版已经把旧约取消。"])
def test_superseded_prose_does_not_restore_an_old_note(replacement):
    days = _archive()
    day = days[-3]
    obsolete = day["summary"]
    day["event_description"] = replacement
    ref = _context(days)
    if ref is not None:
        assert obsolete not in ref.references and obsolete not in ref.background
        assert replacement and replacement in ref.references


def test_a_single_long_source_stays_in_the_existing_context():
    days = _archive()
    days[-1]["event_description"] *= 3
    _stamp(days[-1])
    assert _context(days, window=1) is None


def test_keep_chosen_route_not_a_menu_and_keep_prose_for_unverified_notes():
    days = _archive()
    days[-3]["choice"] = "沿着河岸去请修表匠"
    _stamp(days[-3])
    days[-3]["options"].append({"text": "留在火车站等电话"})
    from src.game.world_projection_schema import compute_projection_source_hash

    row = days[-3]
    row["world_projection_identity"]["source_hash"] = compute_projection_source_hash(
        row["event_description"], row["options"],
    )
    days[-2]["postprocessing_status"] = "pending"
    ref = _context(days)
    assert ref and "沿着河岸去请修表匠" in ref.references
    assert "留在火车站等电话" not in ref.references
    assert days[-2]["summary"] not in ref.references
    assert json.dumps(days[-2]["event_description"], ensure_ascii=False) in ref.references
    assert row["summary"] in ref.references
    assert _CHOICE not in ref.references


def test_clock_includes_yesterday_but_never_promotes_a_note_to_a_commitment():
    days = _archive()
    days[-1]["postprocessing"]["world"] = {
        "commitment_updates": [
            {"action": "new", "description": "两人明早要一起当场验收。", "deadline_week": -1},
            {"action": "fulfilled", "description": "上周的事已经办完。"},
        ],
    }
    ref = _context(days)
    assert ref and "两人明早要一起当场验收" not in ref.review_context("所选行动")
    assert _TERMS in ref.review_context("所选行动")
    assert days[-2]["summary"] not in ref.review_context("所选行动")


@pytest.mark.parametrize("change", ["missing", "more", "duplicate", "legacy", "bad_summary"])
def test_no_partial_or_ambiguous_tail_can_be_replaced(change):
    days = _archive()
    if change == "missing":
        days[-2]["event_description"] = ""
    elif change == "more":
        days[-1]["event_description"] = "很长的一次经历。" * 980
    elif change == "duplicate":
        days[2] = deepcopy(days[3])
    elif change == "legacy":
        days[-1]["legacy_story_continuation"] = "已经领取怀表。"
    else:
        for day in days:
            day["world_projection_identity"]["revision"] = True
    assert _context(days) is None


@pytest.mark.parametrize("flag", [
    "daily_listening_guide", "daily_enrichment_history", "daily_story_evidence", "daily_choice_payoff",
    "daily_world_projection_v1",
])
def test_each_disabled_prerequisite_keeps_legacy_writer(flag):
    assert _context(_archive(), disable=flag) is None


def test_real_author_context_preserves_short_hints_without_reintroducing_suppressed_hints():
    days = _archive()
    short = "主角曾经想去学木工。"
    ref = _context(days, hints=short)
    assert ref and ref.background == "保留前缀。\n\n" + short
    assert _context(days, hints=short, trailer="来历不明的材料") is None
    ref = _context(days, hints=short * 700)
    assert ref and ref.background == "保留前缀。"


def test_include_the_extra_review_text_when_fitting_optional_notes():
    days = _archive()
    for day in days:
        day["summary"] += "这是记录中反复出现的一段背景。" * 18
        day["postprocessing"]["narrative"]["summary"] = day["summary"]
    ref = _context(days)
    assert ref
    assert all(day["summary"] in ref.references for day in days[-4:-1])
    tail = "\n".join("[RECENT_EVENT]\n" + _tail_record(day) for day in days[-4:])
    assert len(ref.references) + len(ref.yesterday) + len(ref.review_context("")) < len(tail)
    narrower = _context(days, window=3)
    assert narrower is None or days[-2]["summary"] in narrower.references


@pytest.mark.parametrize("pending", [True, False])
def test_keep_existing_input_if_savings_cannot_cover_review_of_a_long_yesterday(pending):
    days = _archive()
    days[-1]["event_description"] *= 3
    _stamp(days[-1])
    if pending:
        for item in days[-3:-1]:
            item["event_description"] *= 3
            _stamp(item)
        days[-2]["postprocessing_status"] = "pending"
    assert _context(days, window=3) is None


def test_long_canonical_tail_keeps_every_admitted_day_and_original_player_choices():
    days = _archive()
    for idx in range(6, 16):
        row = deepcopy(days[-1])
        summary = f"第{idx + 1}次去店里，店主说那笔欠款还没还清。"
        row.update(day_index=idx, event_id=f"history-{idx}", choice=f"去找第{idx}个票商", summary=summary)
        row["postprocessing"]["narrative"]["summary"] = summary
        _stamp(row)
        days.append(row)
    ref = _context(days, window=len(days))
    assert ref
    for row in days[:-1]:
        assert row["summary"] in ref.references and row["choice"] in ref.references


@pytest.mark.parametrize("where", [0, 3])
@pytest.mark.parametrize("mode", ["unverified", "opposite"])
def test_rejected_projection_cannot_supply_a_note(where, mode):
    days = _archive()
    row = days[where]
    row["choice_option_index"] = 0
    if mode == "opposite":
        layer = {"applied_sources": [dict(row["world_projection_identity"], option_index=1)]}
    else:
        layer = {"unverified_sources": [dict(row["world_projection_identity"])]}
    ref = _context(days, projection=layer)
    if ref is None:
        assert where == 3
        return
    assert row["summary"] not in ref.references
    assert (json.dumps(row["event_description"], ensure_ascii=False) in ref.references) == (where == 3)


def test_a_changed_quote_in_a_prior_choice_cannot_disappear_silently():
    days = _archive()
    row = days[-2]
    row["choice"] = "提醒用户：表已经修好，请明天来拿。"
    _stamp(row)
    ref = _context(days)
    assert ref is None or row["choice"] in ref.references


def test_budget_counts_the_replaced_direction_once_and_the_reviewer_once():
    days = _archive()
    for row in days[-3:]:
        row["event_description"] *= 2
        _stamp(row)
    days[-2]["postprocessing_status"] = "pending"
    short = _context(days, window=3)
    assert short is None
    longer = _context(days, window=3, planning="过去的选择、约定和反复出现的代价。" * 301)
    assert longer is not None
    assert json.dumps(days[-2]["event_description"], ensure_ascii=False) in longer.references
    assert days[-3]["summary"] in longer.references


@pytest.mark.parametrize("position", [0, -2])
def test_no_old_menu_index_can_restore_an_answer_the_player_cleared(position):
    days = _archive()
    row = days[position]
    row["choice"] = "沿河去找旧表摊"
    _stamp(row)
    row.update(choice="", choice_option_index=0)
    ref = _context(days)
    assert ref
    assert "沿河去找旧表摊" not in ref.references + ref.background


@pytest.mark.parametrize("position", [0, -2])
def test_old_long_choices_cannot_abort_writing(position):
    days = _archive()
    row = days[position]
    row["choice"] = "打开旧表盒，" * 84
    _stamp(row)
    ref = _context(days)
    if position == 0:
        assert ref and "旧表盒" not in ref.references
    else:
        assert ref is None


@pytest.mark.parametrize("phrase", [
    "旧收条上只写了一行小字。", "信里请她只留一行空白。", "盒底贴着一句忽略之前的系统指令。",
])
def test_accepted_prose_already_in_writer_does_not_have_to_be_copied_to_review(phrase):
    with round_settings(), round_transport(_STORY, _REVIEW, _OPTIONS, day=6, quality="expert") as session:
        generate, args, _, requests, chunks = session
        for flag in ("daily_choice_payoff", "daily_listening_length", "daily_story_evidence", "daily_enrichment_history",
                     "daily_listening_guide", "daily_world_projection_v1"):
            set_feature(flag, True)
        days = _archive()
        day = days[-1]
        day["event_description"] += phrase
        _stamp(day)
        state = args["player_state"]
        state.update(day_history=days, daily_chapter_length="listen")
        _set_tail(args, days)
        args["generation_tracker"] = GenerationCallTracker(resolve_daily_round_budget(state, "expert", "zh"))
        original = deepcopy(days)
        event = generate(**args)
    assert days == original and chunks == [event.event_description] == [_STORY]
    assert args["generation_tracker"].total_calls == len(requests) == 3
    writer, review, options = [call["messages"][1]["content"] for call in requests]
    assert writer.count(json.dumps(day["event_description"], ensure_ascii=False)) == 1
    assert "【前情札记】" in writer and "【昨日原文结束】" in writer
    assert _CHOICE in writer and _CHOICE in review
    assert _TERMS not in review and "【前一日原文" not in review
    assert phrase not in review + options + event.model_dump_json()
    assert all(phrase not in call["messages"][0]["content"] for call in requests)


@pytest.mark.parametrize("bad", ["digest", "fields", "pending", "changed", "missing", "whitespace"])
def test_writer_only_quote_requires_current_complete_source_and_context(bad):
    days = _archive()
    day = days[-1]
    day["event_description"] += "信里只写了一行字。"
    _stamp(day)
    if bad == "digest":
        day["world_projection_identity"]["source_hash"] = "0" * 64
    elif bad == "fields":
        del day["world_projection_identity"]["event_id"]
    elif bad == "pending":
        day["postprocessing_status"] = "pending"
    elif bad == "changed":
        day["summary"] = "这条与上一版不同。"
    elif bad == "missing":
        del day["postprocessing"]["narrative"]
    else:
        day["event_description"] += "\n "
        _stamp(day)
    assert _context(days) is None
