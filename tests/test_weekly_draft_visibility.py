"""Regression tests at the summary, public-state and model request boundaries."""

import pytest

from config.feature_flags import set_feature, reset_features
from src.database.collection_snapshot import new_game_state
from src.database.models import SessionLocal
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_projected_weekly_coordinates import raw_weekly_game
from tests.test_regeneration_receipts import game_session, provider as receipt_provider
from tests.test_story_action_branch import REGULAR, action

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider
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
            if kind != "settled":
                assert previous not in str(requests_seen)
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


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("copy", ["integer", "decimal", "all", "story", "decision", "withdrawn"])
async def test_summary_before_answering_reads_only_completed_history(
    provider, convert, earlier, copy,
):
    import json
    from src.services.life_history import life_history
    from tests.story_commit_fixture import ORIGINAL

    _next_event_requests.clear()
    expected = "东城门下的老槐树开花了。"
    draft = "未采纳稿里落下了大雪。"
    turn = int(earlier)
    coords = dict(week=0, round=turn if copy == "integer" else f"{turn}.0")
    row = dict(coords, event_description=draft)
    if copy == "withdrawn":
        row.update(status="superseded", event_id="older", revision=1, choice="离开")
    previous = [dict(week=0, round=0, event_description=expected, choice="看花")] if earlier else []
    records = previous if copy in {"story", "decision"} else previous + [row]
    with raw_weekly_game(0, turn, records=records, convert=convert) as (game, user, reload_session):
        if copy in {"all", "story", "decision"}:
            raw = snapshots(game)[-1]
            if copy in {"story", "all"}:
                raw["story_history"] = [dict(coords, story=draft)]
            if copy in {"decision", "all"}:
                raw["decision_history"] = [dict(coords, event=draft)]
            with SessionLocal.begin() as db:
                db.add(new_game_state(
                    db, game_id=game, week=0, age=raw["age"], state_json=raw,
                ))
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.current_event.event_description == ORIGINAL
        url = f"/api/games/{game}"
        async with client(user) as api:
            result = await api.post(url + "/summary", json={"weeks": 1})
            assert result.status_code == 200
            assert bool(_next_event_requests) == earlier
            wire = json.dumps(_next_event_requests, ensure_ascii=False)
            assert draft not in wire and draft not in result.text
            assert (expected in wire) == earlier
            assert "于谦登上城楼" not in wire
            public = await api.get(url + "/state")
            assert public.status_code == 200 and draft not in public.text
        assert [r["story_text"] for r in life_history(loop.player_state)] == (
            [expected] if earlier else []
        )
        assert snapshots(game) == before


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
@pytest.mark.parametrize("convert", [False, True])
@pytest.mark.parametrize("menu", ["empty", "single", "missing", "damaged", "blank", "all_blank", "valid"])
async def test_partial_menu_does_not_publish_unanswered_drafts_as_history(provider, convert, menu):
    from tests.story_commit_fixture import ORIGINAL

    old = "未作答的另一版。"
    row = dict(week=0, round="0.0", event_description=old)
    with raw_weekly_game(0, 0, records=[row], convert=convert) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        current = raw["current_event_data"]
        if menu == "missing":
            current.pop("options")
        elif menu == "damaged":
            current["options"] = [None]
        elif menu in {"blank", "all_blank"}:
            for option in current["options"][:1 if menu == "blank" else 3]:
                option["text"] = "  "
        elif menu != "valid":
            current["options"] = current["options"][:int(menu == "single")]
        with SessionLocal.begin() as db:
            db.add(new_game_state(
                db, game_id=game, week=0, age=raw["age"], state_json=raw,
            ))
        before = snapshots(game)
        restored = reload_session().game_loop
        assert restored.current_event.event_description == ORIGINAL
        url = f"/api/games/{game}"
        async with client(user) as api:
            summary = await api.post(url + "/summary", json={"weeks": 1})
            public = await api.get(url + "/state")
            assert summary.status_code == public.status_code == 200
            assert not provider[0] and old not in public.text and old not in summary.text
            assert snapshots(game) == before
            assert old not in str(restored.player_state.to_prompt_context())
            assert (await api.post(url + "/save")).status_code == 200
            saved = snapshots(game)
            assert saved[:len(before)] == before
            assert saved[-1]["round_history"] == [row]
            assert "replaced_weekly_records" not in saved[-1]
            again = reload_session().game_loop
            assert again.player_state.round_history == [row]
            public = await api.get(url + "/state")
            assert public.status_code == 200 and old not in public.text and not provider[0]


@pytest.mark.parametrize("kind", ["absent", "blank", "later"])
def test_a_weekly_cursor_alone_never_removes_original_history(kind):
    from copy import deepcopy
    from src.game.daily_timeline import migrate_legacy_state, advance_daily_timeline
    from src.game.state import PlayerState
    from tests.story_commit_fixture import ORIGINAL, OPTIONS

    original = {"week": "0", "round": "0", "event_description": "保留的旧章。"}
    raw = {"week": 0, "current_round": 0, "round_history": [original]}
    if kind != "absent":
        raw["current_event_data"] = dict(
            event_id="tower", revision=5, event_description=ORIGINAL if kind == "later" else "  ",
            options=OPTIONS,
        )
    if kind == "later":
        raw = migrate_legacy_state(raw)
        advance_daily_timeline(raw)
        raw["current_event_data"]["story_date"] = raw["timeline"]["current_date"]
    before = deepcopy(raw)
    player = PlayerState.from_dict(raw)
    assert player.round_history == [original] and not player.replaced_weekly_records
    assert raw == before


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("source", ["round_history", "decision_history", "story_history"])
async def test_hiding_a_withdrawn_entry_does_not_reauthorize_a_bare_index(provider, source):
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", True)
    try:
        with game_session(False, revision=1) as (game, user, reload_session):
            raw = snapshots(game)[-1]
            raw[source] = [dict(
                week="0", round="0.0", choice_text="返身", event_id="old", status="superseded",
            )]
            with SessionLocal.begin() as db:
                db.add(new_game_state(
                    db, game_id=game, week=0, age=raw["age"], state_json=raw,
                ))
            before = snapshots(game)
            loop = reload_session().game_loop
            current = loop.current_event
            assert current.event_id == "tower" and current.revision == 1
            url = f"/api/games/{game}/choice-sync"
            async with client(user) as api:
                stale = await api.post(url, json={"option_index": 0})
                assert stale.status_code == 409 and not provider[0] and snapshots(game) == before
                headers = {"X-Story-Source-SHA256": story_source_digest(current)}
                payload = dict(action("choice"), revision=1)
                chosen = await api.post(url, json=payload, headers=headers)
                loop._daily_postprocessor.shutdown(wait=True)
                saved, count = snapshots(game), len(provider[0])
                assert chosen.status_code == 200 and count
                assert saved[-1]["mood"] == before[-1]["mood"] + 1
                again = await api.post(url, json=payload, headers=headers)
                assert again.status_code == 200 and snapshots(game) == saved
                assert len(provider[0]) == count
    finally:
        reset_features()


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("turn", [1, "1", "1.0"])
@pytest.mark.parametrize("convert", [False, True])
async def test_replacement_never_sends_the_unanswered_draft_or_rewrites_history(
    provider, stream, turn, convert,
):
    from uuid import uuid4
    from tests.test_regeneration_receipts import completed, regenerate

    _next_event_requests.clear()
    previous = "更夫跳下木桥去找走失的孩子。"
    old = "北坡的猎犬咬住了皮靴。"
    mirror = "陌生的青花瓷瓶"
    note = "不要换掉杏花树"
    records = [
        dict(week=0, round=0, event_description=previous, choice="下桥"),
        dict(week=0, round=turn, event_description=old, summary=note),
    ]
    with raw_weekly_game(0, 1, records=records, convert=convert) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        raw["story_history"] = [dict(week=0, round=turn, story=mirror)]
        raw["decision_history"] = [dict(week=0, round=turn, event=note)]
        with SessionLocal.begin() as db:
            db.add(new_game_state(db, game_id=game, week=0, age=raw["age"], state_json=raw))
        loop = reload_session().game_loop
        before = snapshots(game)
        digest = story_source_digest(loop.current_event)
        op = str(uuid4())
        async with client(user) as api:
            response = await regenerate(api, game, op, stream=stream, source=digest)
            result = completed(response)
            loop._daily_postprocessor.shutdown(wait=True)
            saved = snapshots(game)
            assert result["revision"] == 6 and saved[:len(before)] == before
            count = len(provider[0])
            assert count and previous in str(_next_event_requests)
            assert not any(marker in str(_next_event_requests) for marker in (old, mirror, note))
            for name in ("round_history", "story_history", "decision_history"):
                assert saved[-1][name] == raw[name]
            again = await regenerate(api, game, op, stream=not stream, source=digest)
            assert completed(again) == result
            assert len(provider[0]) == count and snapshots(game) == saved


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
async def test_refused_replacement_cannot_expose_the_draft_or_spend_again(provider):
    from uuid import uuid4
    from tests.test_regeneration_receipts import regenerate, stale
    from tests.test_story_commit_boundaries import refuse_write

    _next_event_requests.clear()
    old = "旧稿的木桥已被冲毁。"
    rows = [dict(week="0.0", round="0", event_description=old)]
    with raw_weekly_game(0, 0, records=rows, convert=False) as (game, user, reload_session):
        loop = reload_session().game_loop
        before = snapshots(game)
        digest = story_source_digest(loop.current_event)
        op = str(uuid4())
        async with client(user) as api:
            with refuse_write(game):
                result = await regenerate(api, game, op, source=digest)
            assert "event: error" in result.text and "event: story" not in result.text
            calls = len(provider[0])
            assert calls and old not in str(_next_event_requests)
            restored = reload_session().game_loop
            assert story_source_digest(restored.current_event) == digest
            assert restored.player_state.round_history == rows
            stale(await regenerate(api, game, op, stream=False, source=digest))
            assert len(provider[0]) == calls and snapshots(game) == before


@pytest.mark.parametrize("provider", [_dispatch_next_request], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("convert", [False, True])
@pytest.mark.parametrize("name,additional", [
    ("round_history", dict(event_id="tower", revision=4)),
    ("story_history", dict(event_id="different", revision=2)),
    ("decision_history", {}),
    ("round_history", dict(choice_option_index="0")),
    ("round_history", dict(status="superseded", event_id="prior", revision=2, choice="离开")),
])
async def test_only_unanswered_mirrors_allow_exact_choice_recovery(
    provider, stream, convert, name, additional,
):
    prior = dict(week=0, round=0, choice="上桥", event_description="更夫点起了灯。")
    old = "失踪许久的白马从密林中走了出来。"
    with raw_weekly_game(0, 1, records=[prior], convert=convert) as (game, user, reload_session):
        raw = snapshots(game)[-1]
        row = dict(week="0", round="1.0", **additional)
        row[{"decision_history": "event", "story_history": "story"}.get(name, "event_description")] = old
        raw[name].append(row)
        published = raw["current_event_data"]
        partial = dict(raw, current_event_data=dict(published, options=[]))
        with SessionLocal.begin() as db:
            for version in (raw, partial):
                db.add(new_game_state(db, game_id=game, week=0, age=raw["age"], state_json=version))
                db.flush()
        loop = reload_session().game_loop
        before = snapshots(game)
        assert before[-2:] == [raw, partial]
        url = f"/api/games/{game}"
        async with client(user) as api:
            response = await api.get(url + "/event") if stream else await api.post(url + "/event-sync", json={})
            loop._daily_postprocessor.shutdown(wait=True)
            saved = snapshots(game)
            assert not provider[0] and saved[:len(before)] == before
            if "choice_option_index" in additional or "status" in additional:
                assert saved == before
                assert response.status_code >= 400 or (stream and "event: error" in response.text)
                return
            expected = dict(published)
            if convert:
                expected["story_date"] = loop.player_state.timeline["current_date"]
            assert response.status_code == 200 and old not in response.text
            if stream:
                assert "event: complete" in response.text
            else:
                assert response.json() == expected
            assert saved[-1]["current_event_data"] == expected and saved[-1][name] == raw[name]
            # Rebuild the loop from storage without scheduling the unrelated
            # background illustration worker during the second read.
            reloaded = reload_session().game_loop
            assert reloaded is not loop and reloaded.current_event.model_dump() == expected
            assert (await api.post(url + "/event-sync", json={})).json() == expected
            assert snapshots(game) == saved and not provider[0]
