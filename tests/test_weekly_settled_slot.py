"""A settled weekly slot cannot be made playable again by recovering an old body."""

from copy import deepcopy

import pytest

from config.feature_flags import reset_features, set_feature
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.database.collection_snapshot import new_game_state
from src.database.models import SessionLocal
from src.game.story_edit import story_source_digest
from tests import test_regeneration_receipts as receipts
from tests.story_commit_fixture import GENERATION, OPTIONS_REPLY, PROSE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, db_engine, snapshots  # noqa: F401
from tests.test_weekly_choice_authority import ROUTES, choice, weekly

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipts.provider


@pytest.fixture(autouse=True)
def weekly_reader():
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("daily_timeline_v2", False)
    try:
        yield
    finally:
        reset_features()


def store(game, raw):
    with SessionLocal.begin() as db:
        db.add(new_game_state(db, game_id=game, week=raw["week"], age=raw["age"], state_json=raw))


@pytest.mark.parametrize("provider", [(OPTIONS_REPLY,) + GENERATION], indirect=True)
@pytest.mark.parametrize("entry", ["event-sync", "event"])
@pytest.mark.parametrize("protect", [True, False])
@pytest.mark.parametrize("case", [
    "settled", "short", "string_slot", "earlier_row", "custom", "zero",
    "receipt", "continuation", "decision_history", "story_history",
    "old_round_history", "old_story_history", "old_decision_history", "missing_round", "missing_week",
])
async def test_cold_weekly_read_cannot_reopen_a_settled_slot(provider, case, entry, protect):
    set_feature("protect_narrative_candidates", protect)
    calls, _, _ = provider
    with receipts.game_session(False, current=False) as (game, user, _):
        raw = snapshots(game)[-1]
        row = dict(week=0, round=0, event_description=PROSE, choice="出门")
        if case == "short":
            row["event_description"] = "门开了。"
        if case == "string_slot":
            row.update(week="00.0", round=" 0 ")
        if case == "custom":
            row.update(is_custom=True)
        if case in {"zero", "receipt", "continuation"}:
            row.pop("choice")
            if case == "zero":
                row["choice_option_index"] = 0
            elif case == "receipt":
                row["choice_result"] = {"summary": "出门"}
            else:
                row["story_continuation"] = "他离开了庭院。"
        field = case.removeprefix("old_") if case.endswith("_history") else "round_history"
        if case.startswith("old_"):
            row.pop("choice")
            row.update(status="committed", choice_text="留下")
        elif case in {"missing_round", "missing_week"}:
            row.pop(case.removeprefix("missing_"))
        raw[field] = [row]
        if case == "earlier_row":
            raw[field].append(dict(week=0, round=1, event_description="后来。"))
        store(game, raw)
        session_store.remove(game, user)
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            load = await api.get(url)
            assert load.status_code == 200 and load.json()["current_event"] is None
            assert load.json()["player_state"][field] == raw[field]
            result = await api.get(url + "/event") if entry == "event" else await api.post(url + "/event-sync")
            assert result.status_code == 409
            assert result.json()["detail"]["error"] == "weekly_slot_conflict"
            assert "event: complete" not in result.text
        assert not calls and snapshots(game) == before


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("field", ["round_history", "decision_history", "story_history"])
async def test_existing_menu_with_matching_digest_cannot_repeat_a_settled_choice(route, field):
    with weekly(route) as (game, user, loop, calls):
        event = loop.current_event
        row = dict(week=0, round=0, choice="回家", event_description="上一次。")
        getattr(loop.player_state, field).append(row)
        raw = snapshots(game)[-1]
        raw[field] = [deepcopy(row)]
        store(game, raw)
        before = snapshots(game)
        async with client(user) as api:
            result = await api.post(
                f"/api/games/{game}/{route}",
                headers={"X-Story-Source-SHA256": story_source_digest(event, None)},
                json=dict(choice(route), event_id=event.event_id, revision=event.revision),
            )
            assert result.status_code == 409 or "event: error" in result.text
            assert "event: complete" not in result.text and "event: story" not in result.text
        assert not calls and snapshots(game) == before


@pytest.mark.parametrize(("language", "provider"), [
    ("zh", (OPTIONS_REPLY,) + GENERATION),
    ("en", (receipts.EN_GENERATION[2],) + receipts.EN_GENERATION),
], indirect=["provider"])
@pytest.mark.parametrize("protect", [False, True])
@pytest.mark.parametrize("kind", ["unfinished", "blank", "whitespace_ending", "settled", "later_week", "later_day"])
async def test_weekly_history_never_decides_a_different_chapter(provider, language, protect, kind):
    set_feature("protect_narrative_candidates", protect)
    calls, _, _ = provider
    daily = kind == "later_day"
    playable = daily or kind == "later_week"
    with receipts.game_session(daily, current=playable, language=language) as (game, user, _):
        raw = snapshots(game)[-1]
        prose = PROSE if language == "zh" else receipts.EN_GENERATION[0][0]
        past = dict(week=0, round=0, event_description=prose)
        if kind == "blank":
            past.update(choice="  ", choice_text="\t", continuation=" ")
        elif kind == "whitespace_ending":
            past.update(story_continuation="\n\t")
        elif kind != "unfinished":
            past["choice"] = "回家" if language == "zh" else "Walk home"
        raw.update(round_history=[past], week=int(kind == "later_week"), current_round=0)
        store(game, raw)
        session_store.remove(game, user)
        before = snapshots(game)
        async with client(user) as api:
            url = f"/api/games/{game}"
            loaded = await api.get(url)
            assert loaded.status_code == 200
            result = await api.post(url + "/event-sync")
            if kind == "settled":
                assert result.status_code == 409 and not calls
                assert snapshots(game) == before
                return
            assert result.status_code == 200
            event = result.json()
            assert event["options"]
            if playable:
                assert event["event_description"] == raw["current_event_data"]["event_description"]
                assert not calls and snapshots(game) == before
            else:
                assert event["event_description"] == prose
                assert len(calls) == 1
                assert snapshots(game)[-1]["round_history"] == [past]


@pytest.mark.parametrize("entry", ["event", "event-sync", "regenerate", "regenerate-stream"])
async def test_previously_loaded_menu_cannot_replay_or_replace_a_settled_week(provider, entry):
    calls, _, _ = provider
    with receipts.game_session(False, current=True) as (game, user, _):
        loop = session_store.get(game, user).game_loop
        row = dict(week=0, round=0, choice="回家", event_description="上次。")
        loop.player_state.round_history.append(row)
        raw = snapshots(game)[-1]
        raw["round_history"] = [row]
        store(game, raw)
        before = snapshots(game)
        url = f"/api/games/{game}/{entry}"
        async with client(user) as api:
            if entry in {"event", "regenerate-stream"}:
                result = await api.get(url)
            else:
                result = await api.post(url, json={"language": "zh"})
            assert result.status_code == 409 or "event: error" in result.text
            assert "event: complete" not in result.text and "event: story" not in result.text
        assert not calls and snapshots(game) == before


@pytest.mark.parametrize("provider", [(OPTIONS_REPLY,) + GENERATION], indirect=True)
@pytest.mark.parametrize("field", ["round_history", "decision_history", "story_history"])
@pytest.mark.parametrize("case", ["replacement", "withdrawn_last", "still_committed", "only_withdrawn"])
async def test_retracted_choice_cannot_replace_or_veto_a_later_draft(provider, field, case):
    calls, _, _ = provider
    with receipts.game_session(False, current=False) as (game, user, _):
        raw = snapshots(game)[-1]
        row = dict(week=0, round=0, event_description=receipts.ORIGINAL, status="superseded", choice="回家")
        draft = dict(week=0, round=0, event_description=PROSE)
        if case == "withdrawn_last":
            raw["round_history"] = [draft, row]
            if field != "round_history":
                raw[field] = [row]
        else:
            raw[field] = [row]
            if case == "still_committed":
                raw["decision_history"].append(dict(week=0, round=0, choice="返回"))
            if case != "only_withdrawn":
                raw["round_history"].append(draft)
        store(game, raw)
        session_store.remove(game, user)
        before = snapshots(game)
        async with client(user) as api:
            url = f"/api/games/{game}"
            assert (await api.get(url)).status_code == 200
            reply = await api.post(url + "/event-sync")
            if case == "replacement":
                assert reply.status_code == 200 and reply.json()["event_description"] == PROSE
                assert len(calls) == 1
            else:
                assert reply.status_code == 409 and not calls
                assert snapshots(game) == before


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("active", [True, False])
async def test_retracted_mirror_cannot_revoke_an_independent_choice_or_block_a_new_menu(field, active):
    with weekly("choice-sync") as (game, user, loop, calls):
        current = loop.current_event
        raw = snapshots(game)[-1]
        rows = [dict(week=0, round=0, choice_text="返身", event_id="old", status="superseded")]
        if active:
            rows.insert(0, dict(week=0, round=0, choice_text="出发", status="committed"))
        raw[field] = rows
        setattr(loop.player_state, field, deepcopy(rows))
        store(game, raw)
        before = snapshots(game)
        async with client(user) as api:
            response = await api.post(
                f"/api/games/{game}/choice-sync",
                headers={"X-Story-Source-SHA256": story_source_digest(current, None)},
                json=choice("choice-sync"),
            )
            if active:
                assert response.status_code == 409 and not calls and snapshots(game) == before
            else:
                assert response.status_code == 200 and calls
                assert len(snapshots(game)[-1]["round_history"]) == 1


@pytest.mark.parametrize("field", ["decision_history", "story_history"])
@pytest.mark.parametrize("case", [
    "identity_lost", "unknown", "excerpt", "identical", "older", "different", "revised", "new_body", "new_excerpt",
])
async def test_replacement_requires_comparable_evidence(provider, field, case):
    calls, _, _ = provider
    with receipts.game_session(False, current=True, revision=3) as (game, user, _):
        raw = snapshots(game)[-1]
        current = raw["current_event_data"]
        row = dict(week=0, round=0, choice_text="出门", status="superseded")
        if case in {"identity_lost", "older", "different", "revised"}:
            row.update(event_id="old" if case == "different" else current["event_id"],
                       revision=2 if case == "revised" else 4, story=receipts.ORIGINAL)
        if case in {"identity_lost", "new_body"}:
            del current["event_id"], current["revision"]
        if case in {"new_body", "identical"}:
            row["story"] = PROSE if case == "new_body" else receipts.ORIGINAL
        if case in {"excerpt", "new_excerpt"}:
            row["event"] = (PROSE if case == "new_excerpt" else receipts.ORIGINAL)[:200] + "..."
        raw[field] = [row]
        store(game, raw)
        session_store.remove(game, user)
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            assert (await api.get(url)).status_code == 200
            reply = await api.post(url + "/event-sync")
            if case in {"new_body", "new_excerpt", "different", "revised"}:
                assert reply.status_code == 200 and reply.json()["event_description"] == receipts.ORIGINAL
            else:
                assert reply.status_code == 409
            assert snapshots(game) == before and not calls


@pytest.mark.parametrize("provider", [(OPTIONS_REPLY,) + GENERATION], indirect=True)
@pytest.mark.parametrize("prior", [PROSE, PROSE[:200] + "...", "", receipts.ORIGINAL[:200] + "..."])
async def test_recovered_menu_requires_evidence_the_retracted_choice_was_for_a_different_body(provider, prior):
    calls, _, _ = provider
    with receipts.game_session(False, current=False) as (game, user, _):
        raw = snapshots(game)[-1]
        raw["round_history"] = [dict(week=0, round=0, event_description=PROSE)]
        raw["decision_history"] = [dict(week=0, round=0, event=prior, choice="回家", status="superseded")]
        store(game, raw)
        session_store.remove(game, user)
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            assert (await api.get(url)).status_code == 200
            reply = await api.post(url + "/event-sync")
            if prior == receipts.ORIGINAL[:200] + "...":
                assert reply.status_code == 200 and reply.json()["event_description"] == PROSE
                assert len(calls) == 1
            else:
                assert reply.status_code == 409 and snapshots(game) == before and not calls
