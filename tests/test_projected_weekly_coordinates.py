"""Use the same legacy coordinates for display, settlement and historical scenes."""

from contextlib import contextmanager

import pytest

from config.feature_flags import set_feature, reset_features
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.database.collection_snapshot import new_game_state
from src.database.models import SessionLocal
from src.game.pending_weekly_scene import pending_weekly_scene
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_regeneration_receipts import game_session, provider as receipt_provider
from tests.test_story_action_branch import REGULAR, action

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider


@contextmanager
def raw_weekly_game(week, turn, *, settled=None, scheduled=None, convert=True, records=None):
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", True)
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    try:
        with game_session(False, revision=5) as (game, user, reload_session):
            raw = snapshots(game)[-1]
            for key, value in (("week", week), ("current_round", turn)):
                if value is None:
                    del raw[key]
                else:
                    raw[key] = value
            if settled:
                raw["round_history"] = [dict(
                    week=settled[0], round=settled[1], choice="查看粮道",
                    event_description="城头的灯还亮着。", story_continuation="城门开了。",
                )]
            if records is not None:
                raw["round_history"] = records
            if scheduled:
                raw["scheduled_events"] = [dict(
                    event="复诊", scheduled_week=scheduled[0], scheduled_round=scheduled[1],
                )]
            with SessionLocal.begin() as db:
                db.add(new_game_state(
                    db, game_id=game, week=int(float(week or 0)), age=raw["age"], state_json=raw,
                ))
            set_feature("daily_timeline_v2", convert)
            yield game, user, reload_session
    finally:
        reset_features()


@pytest.mark.parametrize("week,turn,day", [
    (None, None, 0), ("00", None, 0), (None, "1", 2),
    (" 2 ", "02", 20), ("2.0", "0.0", 14), (2, 1, 16),
])
@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("stream", [True, False])
async def test_legacy_coordinates_authorize_only_the_menu_shown(
    week, turn, day, provider, stream,
):
    calls, _, _ = provider
    with raw_weekly_game(week, turn) as (game, user, reload_session):
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.player_state.timeline["day_index"] == day
        url = f"/api/games/{game}"
        async with client(user) as api:
            shown = await api.post(url + "/event-sync", json={})
            assert shown.status_code == 200 and not calls
            assert shown.json() == loop.current_event.model_dump()
            assert snapshots(game) == before
            path = url + ("/choice" if stream else "/choice-sync")
            result = await api.post(
                path, json=dict(action("choice"), revision=5),
                headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
            )
            assert result.status_code == 200
            if stream:
                assert "event: complete" in result.text
            loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)[-1]
            assert after["timeline"]["day_index"] == day + 1
            assert len(after["day_history"]) == 1
            assert pending_weekly_scene(after).day_index == day


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("week,turn", [(0, 0), (None, None), ("00", "0"), (2, 1)])
@pytest.mark.parametrize("history", [("0", "00"), (0, "0.0"), ("2", "01")])
@pytest.mark.parametrize("convert", [False, True])
def test_legacy_selection_is_not_offered_a_second_time(week, turn, provider, history, convert):
    calls, _, _ = provider
    with raw_weekly_game(week, turn, settled=history, convert=convert) as (game, _, reload_session):
        first = snapshots(game)
        loop = reload_session().game_loop
        same = (int(week or 0), int(turn or 0)) == tuple(int(float(n)) for n in history)
        assert (loop.current_event is None) == same
        assert (loop.player_state.current_event_data is None) == same
        assert len(loop.player_state.day_history) == int(convert)
        if same:
            assert pending_weekly_scene(loop.player_state.to_dict()) is None
        assert first == snapshots(game) and not calls


@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("week,turn", [("02", "01"), ("2.0", " 1 "), (None, "0"), (0, 0)])
def test_edit_uses_the_loaded_slot_and_refuses_a_different_one(week, turn, convert):
    from src.game.story_edit import StoryEditConflict, require_source_snapshot

    with raw_weekly_game(week, turn, convert=convert) as (game, _, reload_session):
        loop = reload_session().game_loop
        raw = snapshots(game)[-1]
        require_source_snapshot(loop.current_event, raw, loop.player_state)
        with pytest.raises(StoryEditConflict):
            require_source_snapshot(
                loop.current_event, dict(raw, current_round="2"), loop.player_state,
            )


@pytest.mark.parametrize("field", ["settled", "scheduled"])
@pytest.mark.parametrize("position", [(2.5, 1), (2, 1.5), (2.5, "1.0"), ("02.0", 1.5)])
async def test_fractional_legacy_dates_do_not_identify_a_settled_slot(field, position):
    from src.api.session_store import session_store
    from src.game.daily_timeline import weekly_slot

    with raw_weekly_game(2, 1, **{field: position}) as (game, user, reload_session):
        before = snapshots(game)
        session_store.remove(game, user)
        async with client(user) as api:
            assert (await api.get(f"/api/games/{game}")).status_code == 200
        loop = reload_session().game_loop
        player = loop.player_state
        assert weekly_slot(*position) is None
        assert loop.current_event is not None
        assert player.timeline["day_index"] == 16
        if field == "settled":
            assert player.day_history[0]["day_index"] == 16
        else:
            assert player.scheduled_events[0]["scheduled_date"] == player.timeline["current_date"]
        assert snapshots(game) == before


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("coordinate", [0, "0", "0.0", None])
@pytest.mark.parametrize("stream", [False, True])
async def test_draft_in_history_preserves_only_the_current_unanswered_menu(
    provider, convert, coordinate, stream,
):
    calls, _, _ = provider
    row = {
        "event_description": "城墙上只有半页旧手稿。",
        "choice": "  ", "story_continuation": "\t", "choice_option_index": None,
    }
    if coordinate is not None:
        row.update(week=coordinate, round=coordinate)
    with raw_weekly_game(0, 0, records=[row], convert=convert) as (game, user, reload_session):
        before = snapshots(game)
        current = before[-1]["current_event_data"]
        loop = reload_session().game_loop
        assert loop.current_event is not None
        assert loop.current_event.event_description == current["event_description"]
        assert loop.player_state.round_history == [row]
        if convert:
            assert loop.player_state.timeline["day_index"] == 0
            assert not loop.player_state.day_history
            assert pending_weekly_scene(loop.player_state.to_dict()).day_index == 0
        url = f"/api/games/{game}"
        async with client(user) as api:
            shown = await api.post(url + "/event-sync", json={})
            assert shown.status_code == 200 and not calls
            assert shown.json() == loop.current_event.model_dump()
            assert snapshots(game) == before
            path = url + ("/choice" if stream else "/choice-sync")
            result = await api.post(
                path, json=dict(action("choice"), revision=5),
                headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
            )
            assert result.status_code == 200
            if stream:
                assert "event: complete" in result.text
            loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)[-1]
            if convert:
                assert after["timeline"]["day_index"] == 1
                assert len(after["day_history"]) == 1
                assert after["day_history"][0]["choice"]
            else:
                assert sum(bool(r.get("choice", "").strip()) for r in after["round_history"]) == 1


@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("evidence", [
    {"choice": "移开旧书"}, {"choice_text": "翻开书页"}, {"choice_option_index": 0},
    {"is_custom": True}, {"story_continuation": "城门开了。"}, {"continuation": "纸条散开。"},
    {"choice_result": {"event_id": "earlier"}},
])
def test_real_selection_in_an_earlier_row_still_closes_the_slot(convert, evidence):
    same = dict(week="0", round="0", event_description="城墙上只有半页旧手稿。")
    with raw_weekly_game(0, 0, records=[{**same, **evidence}, same], convert=convert) as (
        game, _, reload_session,
    ):
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.current_event is None
        assert loop.player_state.current_event_data is None
        if convert:
            assert loop.player_state.timeline["day_index"] == 1
            assert pending_weekly_scene(loop.player_state.to_dict()) is None
        assert snapshots(game) == before


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("field", ["story_history", "decision_history", "both"])
async def test_weekly_draft_does_not_outvote_a_real_choice_in_another_record(
    provider, convert, field,
):
    from copy import deepcopy

    calls, _, _ = provider
    with raw_weekly_game(0, 0, convert=False) as (game, user, reload_session):
        before = snapshots(game)[-1]
        loop = reload_session().game_loop
        url = f"/api/games/{game}"
        payload = dict(action("choice"), revision=5)
        async with client(user) as api:
            reply = await api.post(
                url + "/choice-sync", json=payload,
                headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
            )
            assert reply.status_code == 200
            loop._daily_postprocessor.shutdown(wait=True)
            saved = snapshots(game)[-1]
            legacy = deepcopy(before)
            assert saved["mood"] == before["mood"] + 1
            legacy["mood"] = saved["mood"]
            for key in ("story_history", "decision_history"):
                if field in (key, "both"):
                    assert saved[key][-1]["choice"]
                    legacy[key] = saved[key]
            legacy["round_history"] = [{
                "week": "0", "round": 0,
                "event_description": before["current_event_data"]["event_description"],
            }]
            with SessionLocal.begin() as db:
                db.add(new_game_state(
                    db, game_id=game, week=0, age=legacy["age"], state_json=legacy,
                ))
            frozen, count = snapshots(game), len(calls)
            set_feature("daily_timeline_v2", convert)
            restored = reload_session().game_loop
            event = restored.current_event
            headers = {"X-Story-Source-SHA256": story_source_digest(event)} if event else {}
            replay = await api.post(url + "/choice", json=payload, headers=headers)
            restored._daily_postprocessor.shutdown(wait=True)
            assert "event: complete" not in replay.text
            assert restored.current_event is None
            assert snapshots(game) == frozen and len(calls) == count


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("draft", [None, "same", "other", "earlier_id", "earlier_revision", "draft"])
async def test_answer_then_calendar_upgrade_has_only_one_settled_day(provider, draft):
    from src.services.life_history import life_history
    from tests.story_commit_fixture import OPTIONS, ORIGINAL

    calls, _, _ = provider
    row = {} if draft is None else dict(
        week=0, round=0, event_description=ORIGINAL if draft == "same" else "未定稿。",
    )
    if draft in {"earlier_id", "earlier_revision"}:
        row.update(status="superseded", event_id="old" if draft == "earlier_id" else "tower",
                   revision=4, choice="离开")
    elif draft == "draft":
        row["status"] = "draft"
    with raw_weekly_game(0, 0, convert=False, records=[row]) as (game, user, reload_session):
        original = snapshots(game)
        initial = reload_session().game_loop
        event = initial.current_event
        assert event.event_description == ORIGINAL
        async with client(user) as api:
            reply = await api.post(
                f"/api/games/{game}/choice-sync", json=dict(action("choice"), revision=5),
                headers={"X-Story-Source-SHA256": story_source_digest(event)},
            )
            assert reply.status_code == 200
        initial._daily_postprocessor.shutdown(wait=True)
        saved, count = snapshots(game), len(calls)
        assert saved[:len(original)] == original
        assert saved[-1]["replaced_weekly_records"] == [
            {"source": "round_history", "position": 0, "record": row},
        ]
        assert len(saved[-1]["round_history"]) == 1
        assert saved[-1]["round_history"][0]["event_description"] == ORIGINAL
        assert saved[-1]["mood"] == original[-1]["mood"] + 1
        set_feature("daily_timeline_v2", True)
        state = reload_session().game_loop.player_state
        assert snapshots(game) == saved and len(calls) == count
        assert state.timeline["day_index"] == 1
        (day,) = state.day_history
        assert day["choice"] == OPTIONS[0]["text"]
        (published,) = life_history(state)
        assert published["choice_text"] == day["choice"]
        assert ORIGINAL in published["story_text"]


@pytest.mark.parametrize("convert", [False, True])
@pytest.mark.parametrize("evidence", [
    {"choice_option_index": "0"},
    {"effects_applied": {"mood": 1}},
    {"effects": {"mood": 1}, "effects_requested": {"mood": 1}},
    {"status": "superseded", "event_id": "tower", "revision": 5},
])
def test_migrating_incomplete_copies_never_reopens_a_paid_or_withdrawn_menu(convert, evidence):
    row = {"week": "0", "round": 0, "event_description": "灯灭了。", **evidence}
    with raw_weekly_game(0, 0, records=[row], convert=convert) as (game, _, reload_session):
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.current_event is None
        assert snapshots(game) == before


@pytest.mark.parametrize("convert", [False, True])
def test_distinct_replacement_menu_survives_withdrawn_copy(convert):
    row = dict(week=0, round=0, status="superseded", event_id="old", revision=4, choice="出发")
    with raw_weekly_game(0, 0, records=[row], convert=convert) as (game, _, reload_session):
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.current_event.event_id == "tower"
        if convert:
            assert loop.player_state.timeline["day_index"] == 0
        assert snapshots(game) == before


def test_real_choices_on_the_same_date_keep_their_own_text():
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    records = [
        {"week": 0, "round": 0, "event_description": "云开。", "choice": "登山"},
        {"week": 0, "round": 0, "event_description": "雨停。", "choice": "出发"},
    ]
    data = migrate_legacy_state({"round_history": records})
    assert [(day["event_description"], day["choice"]) for day in data["day_history"]] == [
        ("云开。", "登山"), ("雨停。", "出发"),
    ]
    assert [r["choice_text"] for r in life_history(data)] == ["登山", "出发"]


_next_event_requests = []


def _dispatch_next_request(req):
    from src.ai.system_prompts import get_system_prompt
    from tests.story_commit_fixture import OPTIONS_REPLY

    messages = req["messages"]
    _next_event_requests.append(messages)
    system = messages[0]["content"]
    if system == get_system_prompt("story_novelist"):
        return (
            "于谦踏进了小巷，推开半掩着的院门。十余名士兵正在抬着伤员，几个军医放下药箱。"
            "风吹过槐树，叶子沙沙作响。他让大家先在廊下避风，自己则拿着清单穿过院子。"
            "走出大门的那一刻，一位老妇人拉住了他的衣袖：“有个孩子还没回来。”"
        ), "stop"
    if system == get_system_prompt("option_generator"):
        return OPTIONS_REPLY
    try:
        return REGULAR(req)
    except KeyError:
        return "{}", "stop"


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
@pytest.mark.parametrize("kind", ["unanswered", "withdrawn", "settled"])
@pytest.mark.parametrize("week,turn", [(0, 0), (0, "0"), ("0", "0.0"), ("0.0", "0")])
@pytest.mark.parametrize("convert", [False, True])
async def test_next_request_uses_the_settled_text_only(
    kind, week, turn, convert, provider,
):
    from src.ai.system_prompts import get_system_prompt
    from tests.story_commit_fixture import ORIGINAL

    requests_seen = _next_event_requests
    requests_seen.clear()

    previous = "巷尾的哨兵忽然燃起烽火。"
    row = dict(week=week, round=turn, event_description=previous)
    if kind == "withdrawn":
        row.update(status="superseded", event_id="old", revision=4, choice="离开")
    if kind == "settled":
        row.update(choice="看守城门", story_continuation="雁群越过城门。")
    with raw_weekly_game(0, int(kind == "settled"), convert=convert, records=[row]) as (
        game, user, reload_session,
    ):
        loop = reload_session().game_loop
        current = loop.current_event
        assert current.event_description == ORIGINAL
        url = f"/api/games/{game}"
        async with client(user) as api:
            before = snapshots(game)
            response = await api.post(
                url + "/choice-sync", json=dict(action("choice"), revision=5),
                headers={"X-Story-Source-SHA256": story_source_digest(current)},
            )
            assert response.status_code == 200
            loop._daily_postprocessor.shutdown(wait=True)
            saved = snapshots(game)
            assert saved[:len(before)] == before
            cursor = len(requests_seen)
            resumed = reload_session().game_loop
            assert snapshots(game) == saved
            if not convert:
                assert (await api.post(url + "/resume-view/acknowledge")).status_code == 200
            public = await api.get(url + "/state")
            assert public.status_code == 200
            next_event = await api.post(url + "/event-sync", json={})
            assert next_event.status_code == 200
            prompts = [
                msg[-1]["content"] for msg in requests_seen[cursor:]
                if msg[0]["content"] == get_system_prompt("story_novelist")
            ]
            assert prompts and all("于谦登上城楼" in prompt for prompt in prompts)
            assert all((previous in prompt) == (kind == "settled") for prompt in prompts)
            assert "replaced_weekly_records" not in public.text
            assert "replaced_weekly_records" not in resumed.player_state.to_prompt_context()
            assert (previous in public.text) == (kind == "settled")
            if kind == "settled":
                assert saved[-1]["round_history"][0] == row
                assert "replaced_weekly_records" not in saved[-1]
            else:
                assert saved[-1]["replaced_weekly_records"] == [
                    {"source": "round_history", "position": 0, "record": row},
                ]


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("withdrawn", [None, 0, 1])
@pytest.mark.parametrize("choice_source", ["round_history", "decision_history", "story_history"])
def test_mixed_coordinates_keep_same_day_answers_with_their_own_prose(
    project, position, withdrawn, choice_source,
):
    from copy import deepcopy
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    rows = [dict(week=0, round=0, event_description=body) for body in ("云开。", "雨停。")]
    rows[position].update(week="00", round="0.0")
    if withdrawn is not None:
        rows[withdrawn]["status"] = "superseded"
    raw = {"round_history": rows}
    answers = raw.setdefault(choice_source, [dict(week=0, round=0) for _ in rows])
    for answer, choice in zip(answers, ("登山", "出发")):
        answer["choice_text"] = choice
    expected = [(body, choice) for i, (body, choice) in enumerate([
        ("云开。", "登山"), ("雨停。", "出发"),
    ]) if i != withdrawn]
    source = migrate_legacy_state(raw) if project else raw
    before = deepcopy(source)
    for review in (False, True):
        actual = life_history(source, for_review=review)
        assert [(r["story_text"], r["choice_text"]) for r in actual] == expected
        assert source == before
