"""Bind the first choice/edit to the branch that supplied the readable event."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from functools import partial
from threading import Event
from uuid import uuid4

import pytest
from fastapi import Request
from sqlalchemy import event

from config.prompts.story_prompts import get_custom_choice_user_prompt
from src.ai.models import GameEvent
from src.ai.system_prompts import get_system_prompt
from src.api.routers.gameplay.choices import make_choice, make_custom_choice
from src.api.routers.story import regenerate_story_stream, rewrite_story_stream
from src.api.schemas import CustomChoiceRequest, MakeChoiceRequest, RewriteStoryRequest
from src.api.services.ending_review import EndingReview
from src.api.services.save_point_preview import open_preview
from src.api.session_store import SessionStore, session_store
from src.database.models import Game, GameState, RegenerationReceipt, SessionLocal
from src.database.save_point_repository import SavePointRepository
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import GENERATION, OPTIONS_REPLY, ORIGINAL, REWRITE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_delivery_fixture import capture_delivery
from tests.story_snapshot_fixture import before_provider_reply, client, install_newer, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_daily_worker_fence import REPLY, pending
from tests.test_regeneration_receipts import completed, game_session, regenerate, stale
from tests.test_regeneration_receipts import provider as receipt_provider
from tests.test_weekly_choice_authority import CUSTOM, EFFECTS, SUMMARY

delivered = pytest.fixture(capture_delivery)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider
BRANCH = "X-Story-Source-Branch"


def _choice_reply(request, *, custom):
    # Daily enrichment races the summary, world and entity requests. Weekly
    # choices also need prose and consistency. Never select by arrival order.
    system, user = (message["content"] for message in request["messages"])
    if custom and user == get_custom_choice_user_prompt(ORIGINAL, CUSTOM):
        return EFFECTS
    if system == get_system_prompt("story_analyzer"):
        return REPLY if '"items"' in user else SUMMARY
    return {
        get_system_prompt("story_compressor"): SUMMARY,
        get_system_prompt("story_continuation"): GENERATION[0],
        get_system_prompt("consistency_validator"): GENERATION[1],
    }[system]


REGULAR = partial(_choice_reply, custom=False)
CUSTOM_REPLY = partial(_choice_reply, custom=True)
EDIT = ((REWRITE, "stop"), OPTIONS_REPLY)
REVIEWED_EDIT = (EDIT[0], GENERATION[1], OPTIONS_REPLY)
ACTIONS = [
    (daily, route, False, REGULAR)
    for daily in (True, False)
    for route in ("choice-sync", "choice")
] + [
    (False, route, False, CUSTOM_REPLY)
    for route in ("custom-choice-sync", "custom-choice")
] + [
    (daily, route, whole, REVIEWED_EDIT if not daily and route == "rewrite-stream" else EDIT)
    for daily in (True, False)
    for route in ("rewrite", "rewrite-stream")
    for whole in (False, True)
]


def test_losing_cold_load_cannot_reactivate_retired_summary_workers():
    store = SessionStore()
    first, newer = GameLoop(language="zh"), GameLoop(language="en")
    try:
        previous = store.put(7, first, user_id=2)
        previous.ending_review = EndingReview(7, 2, None, "previous", 1)
        pending = first._period_cancelled
        current = store.put(7, newer, user_id=2, language="en")
        assert current.ending_review is None and current.language == "en"
        review = EndingReview(7, 2, None, "current", 1)
        current.ending_review = review
        assert pending.is_set()
        assert store.put(7, first, user_id=2, only_if_absent=True) is current
        assert current.game_loop is newer
        assert current.ending_review is review and current.language == "en"
        assert first._period_cancelled is pending and pending.is_set()
        assert not newer._period_cancelled.is_set()
        store.remove(7, 2)
        assert newer._period_cancelled.is_set()
        store.put(7, first, user_id=2, only_if_absent=True)
        assert pending.is_set() and not first._period_cancelled.is_set()
    finally:
        store.remove(7, 2)
        first.shutdown()
        newer.shutdown()


def action(route, whole=False):
    version = {"event_id": "tower", "revision": 3}
    if route.startswith("rewrite"):
        return {
            **version,
            "request_id": str(uuid4()),
            "full_story": ORIGINAL,
            "segment_to_replace": "" if whole else "他伫立着久久没有说话。",
            "user_instruction": "改成他展开一张旧舆图。",
        }
    return {**version, **({"custom_text": CUSTOM} if route.startswith("custom") else {"option_index": 0})}


@asynccontextmanager
async def rewind(api, game, user):
    owner = session_store.get(game, user)
    point = get_game_db().create_save_point(game, user, owner.game_loop.player_state)
    install_newer(game, owner.game_loop)
    preview = await api.get(f"/api/games/load-save-point/{point}")
    restored = session_store.get(game, user).game_loop
    try:
        result = await api.post(
            f"/api/games/{game}/confirm-save-point",
            headers={"If-Match": preview.headers["etag"]},
        )
        assert result.status_code == 200 and owner.retired
        yield snapshots(game)[-1]["save_branch"]
    finally:
        restored._daily_postprocessor.shutdown(wait=True)
        restored.shutdown()


@pytest.mark.parametrize("daily,route,whole,provider", ACTIONS, indirect=["provider"])
async def test_seen_event_cannot_target_an_identical_rewind(daily, route, whole, provider):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        path = f"/api/games/{game}"
        async with client(user) as tab, client(user) as other:
            visible = (await tab.get(path)).json()
            assert not visible["player_state"].get("save_branch")
            async with rewind(other, game, user) as branch:
                current = (await other.get(path)).json()
                assert current["current_event"] == visible["current_event"]
                assert current["player_state"]["save_branch"] == branch
                before = snapshots(game)
                payload = action(route, whole)
                for headers in ({BRANCH: "original"}, {}, {"Last-Event-ID": "-1"}):
                    response = await tab.post(f"{path}/{route}", json=payload, headers=headers)
                    if response.headers["content-type"].startswith("text/event-stream"):
                        assert "event: error" in response.text and "event: complete" not in response.text
                    else:
                        assert response.status_code == 409
                    assert not requests and snapshots(game) == before


@pytest.mark.parametrize("daily,route,whole,provider", [
    (True, "choice-sync", False, REGULAR),
    (False, "custom-choice", False, CUSTOM_REPLY),
    (False, "rewrite", True, EDIT),
    (True, "rewrite-stream", False, EDIT),
], indirect=["provider"])
async def test_identity_must_match_both_the_worker_and_the_saved_branch(daily, route, whole, provider):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        old_loop = session_store.get(game, user).game_loop
        async with client(user) as api, rewind(api, game, user) as branch:
            # An independent worker still holds its pre-rewind session.
            before = snapshots(game)
            for headers in ({BRANCH: "original"}, {BRANCH: branch}, {}):
                session_store.put(game, old_loop, user_id=user, language="zh")
                response = await api.post(
                    f"/api/games/{game}/{route}", json=action(route, whole), headers=headers
                )
                assert response.status_code == 409
                assert not requests and snapshots(game) == before


@pytest.mark.parametrize("values", [[""], ["other"], ["original", "original"], ["original", "a" * 32]])
async def test_invalid_or_duplicate_branch_is_not_a_legacy_request(provider, values):
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            before = snapshots(game)
            response = await api.post(
                f"/api/games/{game}/choice-sync", json=action("choice-sync"),
                headers=[(BRANCH, v) for v in values],
            )
            assert response.status_code == 400
            assert not provider[0] and snapshots(game) == before


async def test_branch_header_is_allowed_by_browser_preflight(provider):
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            response = await api.options(f"/api/games/{game}/choice", headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": BRANCH,
            })
            assert response.status_code == 200
            assert BRANCH.lower() in response.headers["access-control-allow-headers"].lower()


@pytest.mark.parametrize("daily,route,whole,provider", ACTIONS, indirect=["provider"])
async def test_matching_branch_commits_once_and_replays_on_the_same_branch(daily, route, whole, provider):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        path = f"/api/games/{game}/{route}"
        async with client(user) as api, rewind(api, game, user) as branch:
            payload = action(route, whole)
            headers = {BRANCH: branch}
            result = await api.post(path, json=payload, headers=headers)
            assert result.status_code == 200
            stream = route in ("choice", "custom-choice", "rewrite-stream")
            if stream:
                assert "event: complete" in result.text
                headers["Last-Event-ID"] = "-1"
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)
            assert after[-1]["save_branch"] == branch
            count = len(requests)
            if route.startswith("rewrite"):
                assert after[-1]["current_event_data"]["event_description"] == REWRITE
                assert count == (3 if not daily and route == "rewrite-stream" else 2)
            for cold in (False, True):
                if cold:
                    session_store.remove(game, user)
                    # Only an edit request ID proves which operation produced
                    # a result after a rewind. A choice needs the branch too.
                    if route.startswith("rewrite"):
                        headers.pop(BRANCH)
                replay = await api.post(path, json=payload, headers=headers)
                assert replay.status_code == 200
                if stream:
                    assert "event: complete" in replay.text
                else:
                    assert replay.json() == result.json()
                assert snapshots(game) == after and len(requests) == count
            if route.startswith("rewrite"):
                assert session_store.get(game, user) is None


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("provider", [EDIT], indirect=True)
async def test_weekly_edit_options_cannot_stand_in_for_a_review(provider, whole):
    # Deliberately send choices instead of a verdict for both review attempts.
    with game_session(False) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            before = snapshots(game)
            response = await api.post(
                f"/api/games/{game}/rewrite-stream",
                json=action("rewrite-stream", whole),
                headers={BRANCH: branch},
            )
            assert response.status_code == 200
            assert "event: error" in response.text and '"status": 503' in response.text
            assert "event: complete" not in response.text and "旧舆图" not in response.text
            assert 2 <= len(provider[0]) <= 4
            assert snapshots(game) == before
            assert session_store.get(game, user).game_loop.current_event.event_description == ORIGINAL


@pytest.mark.parametrize("provider", [EDIT], indirect=True)
async def test_old_branch_is_stale_again_after_a_second_rewind(provider):
    with game_session(True) as (game, user, _):
        path = f"/api/games/{game}/rewrite"
        async with client(user) as api, rewind(api, game, user) as first, rewind(api, game, user) as second:
            assert first != second
            payload = action("rewrite")
            before = snapshots(game)
            response = await api.post(path, json=payload, headers={BRANCH: first})
            assert response.status_code == 409 and snapshots(game) == before and not provider[0]
            assert (await api.post(path, json=payload)).status_code == 409
            assert snapshots(game) == before and not provider[0]
            assert (await api.post(path, json=payload, headers={BRANCH: second})).status_code == 200


async def test_cold_stale_request_does_not_publish_an_interrupted_generation_marker(provider):
    with game_session(True) as (game, user, _):
        async with client(user) as api, rewind(api, game, user):
            state = session_store.get(game, user).game_loop.player_state
            state.resume_view = {"phase": "generating", "story_text": ""}
            assert get_game_db().save_game_progress(game, state)
            session_store.remove(game, user)
            before = snapshots(game)
            for headers in ({BRANCH: "original"}, {}):
                response = await api.post(
                    f"/api/games/{game}/choice-sync", json=action("choice-sync"), headers=headers
                )
                assert response.status_code == 409
                assert snapshots(game) == before and not provider[0]
                assert session_store.get(game, user) is None


@pytest.mark.parametrize("cold", [True, False])
async def test_unbound_regeneration_cannot_start_recovery_or_reserve_an_operation(provider, cold):
    with game_session(True) as (game, user, _):
        original = session_store.get(game, user).game_loop
        old_digest = story_source_digest(original.current_event)
        async with client(user) as api, rewind(api, game, user):
            if cold:
                state = session_store.get(game, user).game_loop.player_state
                state.resume_view = {"phase": "generating", "story_text": ""}
                assert get_game_db().save_game_progress(game, state)
                session_store.remove(game, user)
            else:
                session_store.put(game, original, user_id=user, language="zh")
            before = snapshots(game)
            for source in (None, old_digest):
                stale(await regenerate(api, game, str(uuid4()), source=source, stream=False))
                assert snapshots(game) == before and not provider[0]
                if cold:
                    assert session_store.get(game, user) is None
                with SessionLocal() as db:
                    assert not db.query(RegenerationReceipt).filter_by(game_id=game).first()


async def test_rejected_legacy_regeneration_cannot_displace_a_bound_reconnect(provider):
    with game_session(True) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            digest = story_source_digest(session_store.get(game, user).game_loop.current_event, branch)
            first = completed(await regenerate(api, game, None, source=digest))
            before = snapshots(game)
            stale(await regenerate(api, game, str(uuid4()), cursor=-1))
            assert completed(await regenerate(api, game, None, source=digest, cursor=-1)) == first
            assert snapshots(game) == before and len(provider[0]) == 3


def rewind_on_other_worker(game, user, loop):
    """A real restore transaction, without touching this worker's session cache."""
    db = get_game_db()
    state = loop.player_state.model_copy(deep=True)
    point = db.create_save_point(game, user, state)
    install_newer(game, loop)
    source, _ = SavePointRepository().select_save_point(point, user)
    state.last_story_rewrite = None
    assert db.save_game_progress(game, state, restore=source)
    return state.save_branch


async def open_rewrite_stream(game, user, payload):
    # The ASGI test transport buffers the body. Drive the actual endpoint's
    # response iterator to pause exactly after the first frame, before dispatch.
    request = Request({"type": "http", "headers": [(BRANCH.lower().encode(), b"original")]})
    response = await rewrite_story_stream(game, RewriteStoryRequest(**payload), request, user)
    frames = response.body_iterator
    assert "event: status" in await frames.__anext__()
    return frames


@pytest.mark.parametrize("daily,provider", [(True, EDIT), (False, REVIEWED_EDIT)], indirect=["provider"])
@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("remote", [False, True])
async def test_rewind_after_first_edit_frame_blocks_generation_and_old_receipt(daily, provider, replay, remote):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        async with client(user) as api:
            payload = action("rewrite-stream")
            if replay:
                committed = await api.post(
                    f"/api/games/{game}/rewrite-stream", json=payload, headers={BRANCH: "original"}
                )
                assert "event: complete" in committed.text
            frames = await open_rewrite_stream(game, user, payload)
            count = len(requests)
            if remote:
                rewind_on_other_worker(game, user, owner.game_loop)
                assert not owner.retired
            else:
                async with rewind(api, game, user):
                    assert owner.retired
            before = snapshots(game)
            result = "".join([frame async for frame in frames])
            assert len(requests) == count and snapshots(game) == before
            assert "event: error" in result and '"status": 409' in result
            assert "event: complete" not in result and REWRITE not in result
            if remote:
                assert session_store.get(game, user) is None
            else:
                assert session_store.get(game, user).game_loop.player_state.save_branch == before[-1]["save_branch"]


@pytest.mark.parametrize("daily,provider", [(True, EDIT), (False, EDIT)], indirect=["provider"])
async def test_rewind_during_model_call_is_a_save_conflict(daily, provider):
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        async with client(user) as api:
            with before_provider_reply(owner.game_loop, lambda: rewind_on_other_worker(game, user, owner.game_loop)):
                result = await api.post(
                    f"/api/games/{game}/rewrite", json=action("rewrite"), headers={BRANCH: "original"}
                )
            assert result.status_code == 409
            assert snapshots(game)[-1]["current_event_data"]["event_description"] == ORIGINAL
            assert owner.retired


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("provider", [EDIT], indirect=True)
@pytest.mark.parametrize("source", ["original", "current"])
async def test_conflicted_worker_reloads_confirmed_branch_without_evicting_fresh_session(
    daily, source, provider,
):
    with game_session(daily) as (game, user, _):
        path = f"/api/games/{game}"
        async with client(user) as api:
            old = session_store.get(game, user)
            branch = rewind_on_other_worker(game, user, old.game_loop)
            before = snapshots(game)
            stale = await api.post(
                f"{path}/choice-sync", json=action("choice-sync"),
                headers={BRANCH: branch if source == "current" else "original"},
            )
            assert stale.status_code == 409
            read = await api.get(path)
            assert read.status_code == 200 and read.json()["player_state"].get("save_branch") == branch
            fresh = session_store.get(game, user)
            try:
                assert old.retired and not fresh.retired
                stale_tab = await api.post(
                    f"{path}/rewrite", json=action("rewrite"), headers={BRANCH: "original"}
                )
                assert stale_tab.status_code == 409 and session_store.get(game, user) is fresh
                assert (await api.get("/api/games/active")).json()["player_state"]["save_branch"] == branch
                assert not provider[0] and snapshots(game) == before
                accepted = await api.post(
                    f"{path}/rewrite", json=action("rewrite"), headers={BRANCH: branch}
                )
                assert accepted.status_code == 200 and len(provider[0]) == 2
            finally:
                fresh.game_loop.shutdown()


@pytest.mark.parametrize("provider", [EDIT], indirect=True)
@pytest.mark.parametrize("during_save", [False, True])
async def test_new_loop_in_reused_session_survives_a_detached_edit(provider, during_save):
    with game_session(True) as (game, user, _):
        owner = session_store.get(game, user)
        old = owner.game_loop
        fresh = GameLoop(language="zh")

        def replace_loop():
            if during_save:
                rewind_on_other_worker(game, user, old)
            fresh.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
            assert session_store.put(game, fresh, user_id=user) is owner

        try:
            frames = await open_rewrite_stream(game, user, action("rewrite-stream"))
            if not during_save:
                replace_loop()
            with before_provider_reply(old, replace_loop):
                result = "".join([frame async for frame in frames])
            assert "event: error" in result and '"status": 409' in result
            assert "event: complete" not in result
            assert during_save or not provider[0]
            assert not owner.retired and session_store.get(game, user).game_loop is fresh
        finally:
            fresh.shutdown()


@pytest.mark.parametrize("daily,route,provider", [
    (True, "rewrite", EDIT),
    (False, "rewrite-stream", REVIEWED_EDIT),
    (True, "choice-sync", REGULAR),
    (False, "choice", REGULAR),
    (False, "custom-choice-sync", CUSTOM_REPLY),
    (False, "custom-choice", CUSTOM_REPLY),
], indirect=["provider"])
@pytest.mark.parametrize("lookup", [1, 2], ids=["admission", "worker"])
async def test_old_request_cannot_adopt_a_reloaded_loop_during_branch_lookup(
    daily, route, provider, request, lookup,
):
    # Hold the SELECT's snapshot while a second connection restores and
    # publishes the new loop into the same cached session wrapper.
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        old = owner.game_loop
        fresh = GameLoop(language="zh")
        before = None
        lookups = 0

        def reload_while_reading(conn, cursor, statement, *args):
            nonlocal lookups, before
            if "FROM game_states" not in statement:
                return
            lookups += 1
            if lookups != lookup:
                return
            rewind_on_other_worker(game, user, old)
            before = snapshots(game)
            fresh.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
            assert session_store.put(game, fresh, user_id=user) is owner

        event.listen(engine, "after_cursor_execute", reload_while_reading)
        try:
            async with client(user) as api:
                result = await api.post(
                    f"/api/games/{game}/{route}", json=action(route), headers={BRANCH: "original"}
                )
            assert before is not None
            assert len(provider[0]) == 0, (route, result.status_code)
            if lookup == 2 and route in ("choice", "custom-choice", "rewrite-stream"):
                assert "event: error" in result.text and "event: complete" not in result.text
            else:
                assert result.status_code == 409
            assert session_store.get(game, user).game_loop is fresh
            assert old.player_state.save_branch != fresh.player_state.save_branch
            assert snapshots(game) == before
        finally:
            event.remove(engine, "after_cursor_execute", reload_while_reading)
            fresh.shutdown()


@pytest.mark.parametrize("provider", [EDIT], indirect=True)
async def test_unsaved_weekly_preview_keeps_its_owner_and_is_never_published(provider):
    with game_session(False, current=False) as (game, user, _):
        owner = session_store.get(game, user)
        before = snapshots(game)
        payload = action("rewrite")
        for field in ("event_id", "revision", "request_id"):
            payload.pop(field)
        path = f"/api/games/{game}/rewrite"
        async with client(user) as api, client(user + 1) as other:
            denied = await other.post(path, json=payload, headers={BRANCH: "original"})
            assert denied.status_code == 404 and not provider[0]
            result = await api.post(path, json=payload)
            assert result.status_code == 200 and result.json()["persisted"] is False
            assert session_store.get(game, user) is owner and snapshots(game) == before


@pytest.mark.parametrize("provider", [REVIEWED_EDIT], indirect=True)
async def test_queued_unversioned_preview_cannot_use_a_restored_branch(provider):
    with game_session(False, current=False) as (game, user, _):
        owner = session_store.get(game, user)
        payload = action("rewrite-stream")
        for field in ("event_id", "revision", "request_id"):
            payload.pop(field)
        frames = await open_rewrite_stream(game, user, payload)
        rewind_on_other_worker(game, user, owner.game_loop)
        before = snapshots(game)
        result = "".join([frame async for frame in frames])
        assert "event: error" in result and '"status": 409' in result
        assert not provider[0] and snapshots(game) == before
        assert "event: complete" not in result


@pytest.mark.parametrize("daily, route", [(True, "choice"), (False, "choice"), (False, "custom-choice")])
async def test_first_read_after_queued_choice_conflict_sees_the_restored_branch(daily, route, provider):
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        request = Request({"type": "http", "headers": [(BRANCH.lower().encode(), b"original")]})
        endpoint, schema = (
            (make_choice, MakeChoiceRequest) if route == "choice" else (make_custom_choice, CustomChoiceRequest)
        )
        frames = (await endpoint(game, schema(**action(route)), request, user)).body_iterator
        assert "event: status" in await frames.__anext__()
        branch = rewind_on_other_worker(game, user, owner.game_loop)
        before = snapshots(game)
        result = "".join([frame async for frame in frames])
        assert "event: error" in result and "event: complete" not in result
        async with client(user) as api:
            read = await api.get(f"/api/games/{game}")
            active = await api.get("/api/games/active")
            try:
                assert read.json()["player_state"].get("save_branch") == branch
                assert active.json()["player_state"].get("save_branch") == branch
                assert owner.retired and not provider[0] and snapshots(game) == before
            finally:
                session_store.get(game, user).game_loop.shutdown()


@pytest.mark.parametrize("route,provider", [
    ("choice-sync", REGULAR), ("rewrite", EDIT), ("load", EDIT), ("active", EDIT), ("state", EDIT),
], indirect=["provider"])
@pytest.mark.parametrize("winner", ["restored", "preview"])
async def test_cold_restore_never_replaces_a_newer_session_or_preview(request, route, provider, winner):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(True) as (game, user, _):
        old = session_store.get(game, user).game_loop
        point = get_game_db().create_save_point(game, user, old.player_state)
        get_game_db().set_active_game(user, game)
        session_store.remove(game, user)
        installed = {}

        def install_winner(conn, cursor, statement, *args):
            if installed or "FROM game_states" not in statement:
                return
            installed["started"] = True
            if winner == "preview":
                owner = open_preview(point, user)
            else:
                rewind_on_other_worker(game, user, old)
                fresh = GameLoop(language="zh")
                fresh.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
                owner = session_store.put(game, fresh, user_id=user)
            installed.update(owner=owner, loop=owner.game_loop, before=snapshots(game))

        event.listen(engine, "after_cursor_execute", install_winner)
        try:
            async with client(user) as api:
                path = f"/api/games/{game}"
                reads = {"load": path, "state": f"{path}/state", "active": "/api/games/active"}
                if route in reads:
                    response = await api.get(reads[route])
                else:
                    response = await api.post(f"{path}/{route}", json=action(route), headers={BRANCH: "original"})
                current = session_store.get(game, user)
                assert current is installed["owner"] and current.game_loop is installed["loop"]
                assert not current.retired and not provider[0] and snapshots(game) == installed["before"]
                if winner == "preview":
                    assert response.status_code == 409 and current.preview is not None
                elif route in reads:
                    assert response.status_code == 200
                    assert response.json()["player_state"]["save_branch"] == current.game_loop.player_state.save_branch
                else:
                    assert response.status_code == 409
        finally:
            event.remove(engine, "after_cursor_execute", install_winner)
            current = session_store.get(game, user)
            if current and current.game_loop is not installed.get("loop"):
                current.game_loop._daily_postprocessor.shutdown(wait=True)
                current.game_loop.shutdown()
            if "loop" in installed:
                installed["loop"].shutdown()


@pytest.mark.parametrize("lookup", [1, 2, 3], ids=["owned-read", "branch-check", "marker-recovery"])
async def test_recovery_loses_to_a_pending_preview_before_starting_daily_work(request, provider, caplog, lookup):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(True) as (game, user, _):
        loop = session_store.get(game, user).game_loop
        loop.player_state.day_history.append(pending())
        loop.player_state.resume_view = {"phase": "generating", "story_text": ""}
        point = get_game_db().create_save_point(game, user, loop.player_state)
        before = snapshots(game)
        session_store.remove(game, user)
        seen = 0
        preview = None

        def interrupt_recovery(conn, cursor, statement, *args):
            nonlocal seen, preview
            if "FROM game_states" in statement:
                seen += 1
                if seen == lookup:
                    preview = open_preview(point, user)

        event.listen(engine, "after_cursor_execute", interrupt_recovery)
        try:
            with caplog.at_level("INFO", logger="src.game.game_loop"):
                async with client(user) as api:
                    response = await api.post(
                        f"/api/games/{game}/rewrite", json=action("rewrite"), headers={BRANCH: "original"}
                    )
            assert preview is not None and preview.preview is not None
            assert response.status_code == 409 and session_store.get(game, user) is preview
            assert "Daily post-processing retry pending" not in caplog.text
            assert not provider[0] and snapshots(game) == before
        finally:
            event.remove(engine, "after_cursor_execute", interrupt_recovery)
            if preview:
                preview.game_loop.shutdown()


def _read_path(entry, game):
    return {
        "load": f"/api/games/{game}", "active": "/api/games/active",
        "state": f"/api/games/{game}/state",
    }[entry]


@pytest.mark.parametrize("entry", ["load", "active", "state"])
@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("confirmation", ["0", "1"])
async def test_warm_read_follows_remote_rewind_before_any_action(
    daily, entry, confirmation, provider, monkeypatch,
):
    with game_session(daily) as (game, user, _):
        db = get_game_db()
        assert db.set_active_game(user, game)
        owner = session_store.get(game, user)
        loop = owner.game_loop
        original = loop.player_state.model_copy(deep=True)
        point = db.create_save_point(game, user, original)
        install_newer(game, loop)
        loop.load_game(db.load_saved_game(game, user), resume_workers=False)
        assert loop.current_event.event_description == REWRITE
        source, _ = SavePointRepository().select_save_point(point, user)
        assert db.save_game_progress(game, original, restore=source)
        with SessionLocal.begin() as sql:
            sql.get(Game, game).constraint_level = "fast"
        before = snapshots(game)
        monkeypatch.setenv("ENABLE_SAVE_POINT_CONFIRMATION", confirmation)
        try:
            async with client(user) as api:
                result = await api.get(_read_path(entry, game))
                assert result.status_code == 200
                assert result.json()["player_state"].get("save_branch") == original.save_branch
                assert result.json()["current_event"]["event_description"] == ORIGINAL
                assert result.json()["constraint_level"] == "fast"
                assert owner.retired and snapshots(game) == before and not provider[0]
        finally:
            current = session_store.get(game, user)
            if current is not None and current is not owner:
                current.game_loop.shutdown()


@pytest.mark.parametrize("provider", [(REPLY,) * 12], indirect=True)
@pytest.mark.parametrize("entry", ["load", "active", "state"])
@pytest.mark.parametrize("marker", ["pending", "generating"])
async def test_warm_read_observes_remote_work_without_restarting_it(entry, marker, provider):
    from src.services.entity_recognition_service import clear_entity_recognition_cache

    clear_entity_recognition_cache()
    with game_session(True) as (game, user, _):
        db = get_game_db()
        assert db.set_active_game(user, game)
        old = session_store.get(game, user)
        state = old.game_loop.player_state.model_copy(deep=True)
        if marker == "pending":
            state.day_history.append(pending())
        point = db.create_save_point(game, user, state)
        install_newer(game, old.game_loop)
        source, _ = SavePointRepository().select_save_point(point, user)
        assert db.save_game_progress(game, state, restore=source)
        if marker == "generating":
            state.resume_view = {"phase": "generating", "story_text": ""}
            assert db.save_game_progress(game, state)
        before = snapshots(game)
        try:
            async with client(user) as api:
                for _ in range(2):
                    response = await api.get(_read_path(entry, game))
                    assert response.status_code == 200
                    player = response.json()["player_state"]
                    assert player["save_branch"] == state.save_branch
                    if marker == "generating":
                        assert player["resume_view"]["phase"] == "generating"
            assert old.retired
        finally:
            current = session_store.get(game, user)
            if current and current is not old:
                current.game_loop._daily_postprocessor.shutdown(wait=True)
                current.game_loop.shutdown()
        assert not provider[0] and snapshots(game) == before


@pytest.mark.parametrize("entry", ["load", "active", "state"])
async def test_warm_reads_never_expose_an_empty_cache_during_replacement(entry, request, provider):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(False) as (game, user, _):
        assert get_game_db().set_active_game(user, game)
        old = session_store.get(game, user)
        branch = rewind_on_other_worker(game, user, old.game_loop)
        before = snapshots(game)
        ready, release = Event(), Event()

        def pause_first_load(conn, cursor, statement, *args):
            if "FROM game_states" in statement and "JSON_EXTRACT" not in statement and not ready.is_set():
                ready.set()
                assert release.wait(8)

        event.listen(engine, "after_cursor_execute", pause_first_load)
        try:
            async with client(user) as api:
                first = asyncio.create_task(api.get(_read_path(entry, game)))
                try:
                    assert await asyncio.to_thread(ready.wait, 5)
                    observed = session_store.get(game, user)
                    second = await asyncio.wait_for(api.get(_read_path("state", game)), timeout=4)
                    winner = session_store.get(game, user)
                finally:
                    release.set()
                    result = await first
            assert observed is old and old.retired
            assert winner is not old and session_store.get(game, user) is winner
            assert not session_store.allows_delivery(old, old.game_loop)
            for response in (result, second):
                assert response.status_code == 200
                assert response.json()["player_state"]["save_branch"] == branch
            assert not provider[0] and snapshots(game) == before
        finally:
            event.remove(engine, "after_cursor_execute", pause_first_load)
            current = session_store.get(game, user)
            if current and current is not old:
                current.game_loop.shutdown()


@pytest.mark.parametrize("entry", ["load", "active", "state"])
@pytest.mark.parametrize("winner", ["preview", "reload", "removed"])
@pytest.mark.parametrize("lookup", [1, 2, 3], ids=["branch", "saved-game", "last-check"])
async def test_warm_read_does_not_displace_an_owner_installed_during_lookup(
    entry, winner, lookup, provider, request,
):
    engine = request.getfixturevalue("db_engine")
    with game_session(True) as (game, user, _):
        db = get_game_db()
        assert db.set_active_game(user, game)
        old = session_store.get(game, user)
        point = db.create_save_point(game, user, old.game_loop.player_state)
        branch = rewind_on_other_worker(game, user, old.game_loop)
        before = snapshots(game)
        installed = {}
        seen = 0

        def install(conn, cursor, statement, *args):
            nonlocal seen
            if "FROM game_states" not in statement:
                return
            seen += 1
            if seen != lookup:
                return
            if winner == "removed":
                assert session_store.remove(game, user)
                installed["removed"] = True
                return
            if winner == "preview":
                owner = open_preview(point, user)
            else:
                fresh = GameLoop(language="zh")
                fresh.load_game(db.load_saved_game(game, user), resume_workers=False)
                owner = session_store.put(game, fresh, user_id=user)
                assert owner is old and not old.retired
            installed.update(owner=owner, loop=owner.game_loop)

        event.listen(engine, "after_cursor_execute", install)
        try:
            async with client(user) as api:
                response = await api.get(_read_path(entry, game))
            if winner == "removed":
                assert installed.get("removed") and response.status_code == 409
                assert session_store.get(game, user) is None and old.retired
                assert not provider[0] and snapshots(game) == before
                return
            assert "owner" in installed
            current = session_store.get(game, user)
            assert current is installed["owner"] and current.game_loop is installed["loop"]
            assert not current.retired and not provider[0] and snapshots(game) == before
            if winner == "preview":
                assert response.status_code == 409 and current.preview is not None
            else:
                assert response.status_code == 200
                assert response.json()["player_state"]["save_branch"] == branch
        finally:
            event.remove(engine, "after_cursor_execute", install)
            if "loop" in installed:
                installed["loop"].shutdown()


async def test_warm_read_keeps_a_draft_with_no_snapshot_and_respects_ownership(provider):
    from scripts.model_smoke import _create_owned_fixture

    with game_session(True) as (game, user, _):
        author, draft = _create_owned_fixture(language="zh")
        loop = GameLoop(language="zh")
        loop.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
        owner = session_store.put(draft, loop, user_id=author)
        assert get_game_db().set_active_game(author, draft)
        try:
            async with client(author) as api, client(user) as other:
                for entry in ("load", "active", "state"):
                    path = _read_path(entry, draft)
                    if entry != "active":
                        assert (await other.get(path)).status_code == 404
                    result = await api.get(path)
                    assert result.status_code == 200 and result.json()["current_event"]["event_description"] == ORIGINAL
                    assert session_store.get(draft, author) is owner and owner.game_loop is loop
                    assert not provider[0] and snapshots(draft) == []
        finally:
            session_store.remove(draft, author)
            loop.shutdown()


@pytest.mark.parametrize("lookup", [1, 2, 3], ids=["branch", "saved-game", "last-check"])
async def test_warm_read_refuses_unverified_state_without_evicting_the_owner(request, provider, lookup):
    engine = request.getfixturevalue("db_engine")
    with game_session(True) as (game, user, _):
        owner = session_store.get(game, user)
        branch = rewind_on_other_worker(game, user, owner.game_loop)
        lock = engine.raw_connection()
        seen = 0

        def block(conn, cursor, statement, *args):
            nonlocal seen
            if "FROM game_states" not in statement:
                return
            seen += 1
            if seen == lookup:
                conn.connection.driver_connection.execute("PRAGMA busy_timeout=1")
                lock.execute("BEGIN EXCLUSIVE")

        async with client(user) as api:
            event.listen(engine, "before_cursor_execute", block)
            try:
                result = await api.get(f"/api/games/{game}/state")
            finally:
                lock.rollback()
                lock.close()
                event.remove(engine, "before_cursor_execute", block)
            assert result.status_code == 503 and ORIGINAL not in result.text
            assert session_store.get(game, user) is owner and not owner.retired
            try:
                retry = await api.get(f"/api/games/{game}/state")
                assert retry.status_code == 200 and retry.json()["player_state"]["save_branch"] == branch
                assert not provider[0]
            finally:
                current = session_store.get(game, user)
                if current and current is not owner:
                    current.game_loop.shutdown()


def test_branch_projection_does_not_decode_superseded_snapshots(request, provider):
    from src.database.state_repository import latest_snapshot_branch

    engine = request.getfixturevalue("db_engine")
    with game_session(True) as (game, user, _):
        owner = session_store.get(game, user)
        branch = rewind_on_other_worker(game, user, owner.game_loop)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE game_states SET state_json = 'unreadable' "
                "WHERE game_id = ? AND state_id < (SELECT max(state_id) FROM game_states WHERE game_id = ?)",
                (game, game),
            )
        with SessionLocal() as db:
            assert latest_snapshot_branch(db, game) == branch


@pytest.mark.parametrize("confirmation", ["0", "1"])
async def test_warm_read_uses_one_branch_projection_per_request(request, provider, monkeypatch, confirmation):
    monkeypatch.setenv("ENABLE_SAVE_POINT_CONFIRMATION", confirmation)
    engine = request.getfixturevalue("db_engine")
    statements = []

    def observe(conn, cursor, statement, *args):
        if "FROM game_states" in statement:
            statements.append(statement)

    with game_session(True) as (game, user, _):
        path = f"/api/games/{game}"
        event.listen(engine, "before_cursor_execute", observe)
        try:
            async with client(user) as api:
                owner = session_store.get(game, user)
                owner.game_loop.player_state.resume_view = {"phase": "generating", "story_text": ""}
                for route in (path, "/api/games/active", f"{path}/state"):
                    result = await api.get(route)
                    assert result.status_code == 200
                    assert result.json()["player_state"]["resume_view"]["phase"] == "generating"
                    assert session_store.get(game, user) is owner
                    assert len(statements) == 1 and "JSON_EXTRACT" in statements.pop()
                result = await api.post(
                    f"{path}/rewrite", json=action("rewrite"), headers={BRANCH: "a" * 32}
                )
                assert result.status_code == 409 and not provider[0]
                assert len(statements) == 1 and "JSON_EXTRACT" in statements.pop()
                session_store.remove(game, user)
                assert (await api.get(path)).status_code == 200
                assert len(statements) == 2 and "JSON_EXTRACT" in statements[-1]
        finally:
            event.remove(engine, "before_cursor_execute", observe)
            owner = session_store.get(game, user)
            if owner:
                owner.game_loop.shutdown()


async def test_unpublished_session_is_not_evicted_by_a_header_or_a_failed_branch_read(provider):
    with game_session(False, current=False) as (game, user, _):
        draft_id = game + 1000
        loop = GameLoop(language="zh")
        loop.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
        cached = session_store.put(draft_id, loop, user_id=user)
        try:
            async with client(user) as api:
                denied = await api.post(
                    f"/api/games/{draft_id}/rewrite", json=action("rewrite"), headers={BRANCH: "original"}
                )
                assert denied.status_code == 409 and not provider[0]
                assert not cached.retired and session_store.get(draft_id, user) is cached
        finally:
            session_store.remove(draft_id, user)
            loop.shutdown()


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("identified", [False, True])
async def test_rewind_before_regeneration_dispatch_cannot_claim_an_operation(provider, daily, identified):
    with game_session(daily) as (game, user, _):
        old = session_store.get(game, user)
        op = str(uuid4()) if identified else None
        headers = [(b"x-operation-id", op.encode())] if op else []
        request = Request({"type": "http", "headers": headers})
        response = await regenerate_story_stream(game, request, user)
        branch = rewind_on_other_worker(game, user, old.game_loop)
        before = snapshots(game)
        frames = "".join([frame async for frame in response.body_iterator])
        assert "event: error" in frames and "event: complete" not in frames
        assert len(provider[0]) == 0 and snapshots(game) == before
        with SessionLocal() as db:
            assert not db.query(RegenerationReceipt).filter_by(game_id=game).first()
        async with client(user) as api:
            for path in (f"/api/games/{game}", "/api/games/active"):
                assert (await api.get(path)).json()["player_state"]["save_branch"] == branch
            if op:
                loop = session_store.get(game, user).game_loop
                source = story_source_digest(loop.current_event, branch)
                completed(await regenerate(api, game, op, source=source))


@pytest.mark.parametrize("rewound", [False, True])
@pytest.mark.parametrize("timing", ["write_lock", "after_flush", "after_commit"])
async def test_preview_during_regeneration_reservation_leaves_operation_reusable(
    request, provider, rewound, timing,
):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(True) as (game, user, _):
        async with client(user) as api, AsyncExitStack() as stack:
            if rewound:
                await stack.enter_async_context(rewind(api, game, user))
            owner = session_store.get(game, user)
            loop = owner.game_loop
            point = get_game_db().create_save_point(game, user, loop.player_state)
            before = snapshots(game)
            source = story_source_digest(loop.current_event, loop.player_state.save_branch)
            op = str(uuid4())
            preview = None

            def open_during_reservation(db, *_):
                nonlocal preview
                if preview is None and any(isinstance(row, RegenerationReceipt) for row in db):
                    preview = open_preview(point, user)
                    stack.callback(preview.game_loop.shutdown)

            if timing == "write_lock":
                waiting = Event()

                def observe(conn, cursor, statement, *args):
                    if statement.startswith("UPDATE games SET updated_at = updated_at"):
                        waiting.set()

                # A different connection really owns the writer lock. The SQL
                # hook only tells us the request has reached the blocked write.
                with engine.connect() as writer:
                    writer.exec_driver_sql("BEGIN IMMEDIATE")
                    event.listen(engine, "before_cursor_execute", observe)
                    task = asyncio.create_task(regenerate(api, game, op, source=source))
                    try:
                        assert await asyncio.to_thread(waiting.wait, 3)
                        preview = await asyncio.wait_for(asyncio.to_thread(open_preview, point, user), 3)
                        stack.callback(preview.game_loop.shutdown)
                        assert owner.retired and not task.done()
                    finally:
                        event.remove(engine, "before_cursor_execute", observe)
                        writer.rollback()
                        result = await task
            else:
                event.listen(SessionLocal, timing, open_during_reservation)
                try:
                    result = await regenerate(api, game, op, source=source)
                finally:
                    event.remove(SessionLocal, timing, open_during_reservation)

            assert preview is not None and session_store.get(game, user) is preview
            stale(result)
            assert owner.retired and not provider[0] and snapshots(game) == before
            with SessionLocal() as db:
                assert not db.query(RegenerationReceipt).filter_by(game_id=game).first()
            read = await api.get(f"/api/games/{game}")
            assert read.status_code == 200
            stack.callback(session_store.get(game, user).game_loop.shutdown)
            saved = read.json()
            digest = story_source_digest(
                GameEvent.model_validate(saved["current_event"]), saved["player_state"].get("save_branch"),
            )
            accepted = completed(await regenerate(api, game, op, source=digest))
            assert accepted["revision"] == 4 and len(provider[0]) == 3
            assert snapshots(game)[-1]["current_event_data"] == accepted


async def test_resumed_preview_cannot_revive_retired_owner_during_receipt_delivery(request, provider):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(True) as (game, user, _):
        async with client(user) as api, AsyncExitStack() as stack:
            owner = session_store.get(game, user)
            point = get_game_db().create_save_point(game, user, owner.game_loop.player_state)
            op = str(uuid4())
            req = Request({"type": "http", "headers": [(b"x-operation-id", op.encode())]})
            frames = (await regenerate_story_stream(game, req, user)).body_iterator
            async for frame in frames:
                if '"phase": "completed"' in frame:
                    break
            else:
                pytest.fail("No committed operation")
            before = snapshots(game)
            running = asyncio.get_running_loop()
            preview = None

            def resume_while_reading(conn, cursor, statement, *args):
                nonlocal preview
                if preview is None and "FROM regeneration_receipts" in statement:
                    preview = open_preview(point, user)
                    stack.callback(preview.game_loop.shutdown)
                    read = asyncio.run_coroutine_threadsafe(api.get(f"/api/games/{game}"), running)
                    assert read.result(timeout=3).status_code == 200
                    stack.callback(session_store.get(game, user).game_loop.shutdown)

            event.listen(engine, "after_cursor_execute", resume_while_reading)
            try:
                rest = "".join([frame async for frame in frames])
            finally:
                event.remove(engine, "after_cursor_execute", resume_while_reading)
            assert preview is not None and preview.retired and owner.retired
            assert "event: error" in rest and "STALE_EVENT_REVISION" in rest
            assert "event: story" not in rest and "event: complete" not in rest
            assert completed(await regenerate(api, game, op))["revision"] == 4
            assert len(provider[0]) == 3 and snapshots(game) == before


@pytest.mark.parametrize("route,daily,provider", [
    ("choice", True, REGULAR), ("choice", False, REGULAR),
    ("custom-choice", False, CUSTOM_REPLY),
], indirect=["provider"])
async def test_only_the_bound_page_can_read_a_rewound_choice(provider, route, daily):
    with game_session(daily, revision=1) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            url = f"/api/games/{game}/{route}"
            payload = dict(action(route), revision=1)
            accepted = await api.post(url + "-sync", json=payload, headers={BRANCH: branch})
            assert accepted.status_code == 200
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            calls, before = len(provider[0]), snapshots(game)
            just_action = {k: v for k, v in payload.items() if k not in ("event_id", "revision")}
            for cold in (False, True):
                if cold:
                    session_store.remove(game, user)
                for body in (just_action, payload):
                    for path in (url, url + "-sync"):
                        rejected = await api.post(path, json=body)
                        assert rejected.status_code == 409 and "event: complete" not in rejected.text
                assert len(provider[0]) == calls and snapshots(game) == before


@pytest.mark.parametrize("daily,provider", [(True, EDIT), (False, EDIT)], indirect=["provider"])
@pytest.mark.parametrize("dismiss", [False, True])
async def test_cold_edit_receipt_respects_a_new_preview(daily, provider, dismiss):
    with game_session(daily) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            state = session_store.get(game, user).game_loop.player_state
            point = get_game_db().create_save_point(game, user, state)
            payload = action("rewrite")
            first = await api.post(f"/api/games/{game}/rewrite", json=payload, headers={BRANCH: branch})
            assert first.status_code == 200
            calls, before = len(provider[0]), snapshots(game)
            session_store.remove(game, user)
            request = Request({"type": "http", "headers": []})
            response = await rewrite_story_stream(game, RewriteStoryRequest(**payload), request, user)
            frames = response.body_iterator
            assert "event: status" in await frames.__anext__()
            assert session_store.get(game, user) is None
            preview = open_preview(point, user)
            current = preview
            try:
                if dismiss:
                    assert (await api.get(f"/api/games/{game}")).status_code == 200
                    current = session_store.get(game, user)
                    assert preview.retired and current.preview is None
                result = "".join([frame async for frame in frames])
                assert "event: complete" not in result and "event: error" in result
                assert "旧舆图" not in result and session_store.get(game, user) is current
                assert len(provider[0]) == calls and snapshots(game) == before
            finally:
                if current is not preview:
                    current.game_loop.shutdown()
                preview.game_loop.shutdown()


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("dismiss", [False, True])
async def test_cold_regeneration_receipt_respects_a_new_preview(daily, provider, dismiss):
    with game_session(daily) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            loop = session_store.get(game, user).game_loop
            point = get_game_db().create_save_point(game, user, loop.player_state)
            source = story_source_digest(loop.current_event, branch)
            op = str(uuid4())
            completed(await regenerate(api, game, op, source=source))
            calls, before = len(provider[0]), snapshots(game)
            session_store.remove(game, user)
            request = Request({"type": "http", "headers": [(b"x-operation-id", op.encode())]})
            response = await regenerate_story_stream(game, request, user)
            assert session_store.get(game, user) is None
            preview = open_preview(point, user)
            current = preview
            try:
                if dismiss:
                    assert (await api.get(f"/api/games/{game}")).status_code == 200
                    current = session_store.get(game, user)
                    assert preview.retired and current.preview is None
                result = "".join([frame async for frame in response.body_iterator])
                assert "event: complete" not in result and "event: error" in result
                assert "event: story" not in result and session_store.get(game, user) is current
                assert len(provider[0]) == calls and snapshots(game) == before
            finally:
                if current is not preview:
                    current.game_loop.shutdown()
                preview.game_loop.shutdown()


@pytest.mark.parametrize("provider", [EDIT], indirect=True)
async def test_same_edit_text_without_an_operation_cannot_prove_a_rewound_receipt(provider):
    with game_session(True) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            payload = action("rewrite")
            payload.pop("request_id")
            url = f"/api/games/{game}/rewrite"
            accepted = await api.post(url, json=payload, headers={BRANCH: branch})
            assert accepted.status_code == 200
            calls, before = len(provider[0]), snapshots(game)
            assert (await api.post(url, json=payload)).status_code == 409
            assert len(provider[0]) == calls and snapshots(game) == before


def assert_stale_delivery(result, route):
    if route in ("choice", "custom-choice", "rewrite-stream"):
        assert "event: error" in result.text and "event: complete" not in result.text
        assert "event: story" not in result.text
        assert ('"status": 409' if route == "rewrite-stream" else "STALE_EVENT_REVISION") in result.text
    else:
        assert result.status_code == 409
    assert "旧舆图" not in result.text and "next_timeline" not in result.text


@pytest.mark.parametrize("provider", [(REPLY,) * 12], indirect=True)
@pytest.mark.parametrize("field", ["player_name", "life_vision"])
@pytest.mark.parametrize("legacy", ["missing", "blank", "null", "current"])
async def test_daily_recovery_preserves_the_profile_used_by_the_loader(provider, field, legacy):
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            path = f"/api/games/{game}/choice-sync"
            payload = action("choice-sync")
            headers = {BRANCH: "original"}
            first = await api.post(path, json=payload, headers=headers)
            assert first.status_code == 200
            original = session_store.get(game, user).game_loop
            original._daily_postprocessor.shutdown(wait=True)
            assert session_store.remove(game, user)
            expected = getattr(original.player_state, field)
            assert expected and get_game_db().set_active_game(user, game)
            with SessionLocal.begin() as db:
                row = db.get(Game, game)
                row.initial_state = {
                    **row.initial_state, field: "旧值" if legacy == "current" else expected,
                }
                last = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                raw = deepcopy(last.state_json)
                if legacy == "missing":
                    del raw[field]
                elif legacy != "current":
                    raw[field] = None if legacy == "null" else ""
                record = raw["day_history"][-1]
                record["postprocessing_status"] = "pending"
                for key in ("postprocessing", "summary", "postprocessing_error"):
                    record.pop(key, None)
                last.state_json = raw
            before = len(provider[0])
            stored = snapshots(game)
            replay = await api.post(path, json=payload, headers=headers)
            try:
                owner = session_store.get(game, user).game_loop
                owner._daily_postprocessor.submit(int).result(timeout=5)
                assert len(provider[0]) == before and snapshots(game) == stored
                response = await api.get(_read_path("active", game))
                assert response.status_code == 200 and replay.status_code == 200
                assert replay.json() == first.json()
                owner._daily_postprocessor.submit(int).result(timeout=5)
                result = snapshots(game)[-1]
                assert result["day_history"][-1]["postprocessing_status"] == "complete"
                assert result[field] == getattr(owner.player_state, field) == expected
            finally:
                current = session_store.get(game, user)
                if current:
                    current.game_loop.shutdown()


@pytest.mark.parametrize("provider", [(REPLY,) * 12], indirect=True)
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("route", ["choice-sync", "choice"])
@pytest.mark.parametrize("status", ["failed", "pending"])
@pytest.mark.parametrize("resume", ["cold", "load", "active", "peer", "removed"])
async def test_cold_story_receipt_cannot_authorize_daily_recovery(
    provider, bound, route, status, resume, request,
):
    """Race-independent version of a cold replay after enrichment failed."""
    from src.services.entity_recognition_service import clear_entity_recognition_cache

    engine = request.getfixturevalue("db_engine")
    clear_entity_recognition_cache()
    with game_session(True) as (game, user, _):
        path = f"/api/games/{game}/{route}"
        payload = action(route)
        headers = {BRANCH: "original"} if bound else {}
        async with client(user) as api:
            first = await api.post(path, json=payload, headers=headers)
            assert first.status_code == 200 and "event: error" not in first.text
            assert get_game_db().set_active_game(user, game)
            original = session_store.get(game, user).game_loop
            original._daily_postprocessor.shutdown(wait=True)
            state = original.player_state.model_copy(deep=True)
            assert state.day_history[-1]["event_id"] == payload["event_id"]
            state.day_history[-1]["postprocessing_status"] = status
            state.day_history[-1].pop("postprocessing", None)
            state.day_history[-1].pop("summary", None)
            assert get_game_db().save_game_progress(game, state)
            assert session_store.remove(game, user)
            stored, count = snapshots(game), len(provider[0])
            if route == "choice":
                headers["Last-Event-ID"] = "-1"

            replay = await api.post(path, json=payload, headers=headers)
            cold = session_store.get(game, user).game_loop
            try:
                cold._daily_postprocessor.submit(int).result(timeout=5)
                assert len(provider[0]) == count
                assert snapshots(game) == stored
                assert replay.status_code == 200
                if route == "choice":
                    assert "event: complete" in replay.text and "event: error" not in replay.text
                else:
                    assert replay.json() == first.json()
                poll = await api.get(_read_path("state", game))
                assert poll.status_code == 200
                cold._daily_postprocessor.submit(int).result(timeout=5)
                assert len(provider[0]) == count and snapshots(game) == stored
                if resume == "removed":
                    seen = 0

                    def remove_after_branch_lookup(conn, cursor, statement, *args):
                        nonlocal seen
                        if "FROM game_states" in statement:
                            seen += 1
                            if seen == 2:
                                assert session_store.remove(game, user)

                    event.listen(engine, "after_cursor_execute", remove_after_branch_lookup)
                    try:
                        response = await api.get(_read_path("active", game))
                        assert seen >= 2 and response.status_code == 409
                        cold._daily_postprocessor.submit(int).result(timeout=5)
                        assert len(provider[0]) == count and snapshots(game) == stored
                    finally:
                        event.remove(engine, "after_cursor_execute", remove_after_branch_lookup)
                        cold.shutdown()
                    return
                if resume == "peer":
                    from src.api.services.daily_worker_save import bind_daily_worker

                    # Finish on another worker after the branch lookup while
                    # the explicit load is waiting for the local mutation lock.
                    peer = GameLoop(language="zh")
                    bind_daily_worker(peer, game)
                    data = get_game_db().load_saved_game(game, user)
                    entered, released = Event(), Event()

                    def observed(conn, cursor, statement, *args):
                        if "FROM game_states" in statement:
                            entered.set()

                    def checked_in(*args):
                        if entered.is_set():
                            released.set()

                    event.listen(engine, "after_cursor_execute", observed)
                    event.listen(engine, "checkin", checked_in)
                    try:
                        with cold._daily_mutation_lock:
                            read = asyncio.create_task(api.get(_read_path("load", game)))
                            assert await asyncio.to_thread(released.wait, 5)
                            peer.load_game(data)
                            peer._daily_postprocessor.submit(int).result(timeout=5)
                            completed = snapshots(game)
                            assert completed[-1]["day_history"][-1]["postprocessing_status"] == "complete"
                            settled = len(provider[0])
                            assert settled > count
                        assert (await asyncio.wait_for(read, 5)).status_code == 200
                        cold._daily_postprocessor.submit(int).result(timeout=5)
                        assert len(provider[0]) == settled and snapshots(game) == completed
                    finally:
                        event.remove(engine, "after_cursor_execute", observed)
                        event.remove(engine, "checkin", checked_in)
                        peer.shutdown()
                    return
                if resume == "cold":
                    session_store.remove(game, user)
                    cold.shutdown()
                # Only an explicit load can resume the already pending work.
                load = _read_path("load" if resume == "cold" else resume, game)
                assert (await api.get(load)).status_code == 200
                resumed = session_store.get(game, user).game_loop
                resumed._daily_postprocessor.submit(int).result(timeout=5)
                assert len(provider[0]) > count
                assert snapshots(game)[-1]["day_history"][-1]["postprocessing_status"] == "complete"
                settled = len(provider[0])
                assert (await api.get(load)).status_code == 200
                resumed._daily_postprocessor.submit(int).result(timeout=5)
                assert len(provider[0]) == settled
            finally:
                current = session_store.get(game, user)
                if current:
                    current.game_loop.shutdown()


@pytest.mark.parametrize("mode", ["bound", "legacy", "legacy_cold"])
@pytest.mark.parametrize("daily,route,provider,cursor,lookup", [
    (True, "choice-sync", REGULAR, None, "receipt"),
    (True, "choice", REGULAR, "-1", "receipt"),
    (False, "choice-sync", REGULAR, None, "admission"),
    (False, "custom-choice", CUSTOM_REPLY, "0", "admission"),
    (False, "choice-sync", REGULAR, None, "receipt"),
    (False, "custom-choice-sync", CUSTOM_REPLY, None, "receipt"),
    (False, "choice", REGULAR, "-1", "receipt"),
    (False, "custom-choice", CUSTOM_REPLY, "0", "receipt"),
    (True, "rewrite", EDIT, None, "receipt"),
    (False, "rewrite", EDIT, None, "receipt"),
    (True, "rewrite-stream", EDIT, None, "receipt"),
    (False, "rewrite-stream", REVIEWED_EDIT, None, "receipt"),
], indirect=["provider"])
async def test_bound_delivery_rechecks_a_receipt_read_during_remote_restore(
    daily, route, provider, cursor, lookup, request, mode,
):
    sink = request.getfixturevalue("delivered") if route.startswith("rewrite") else None
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        previous = owner.game_loop.player_state.model_copy(deep=True)
        database = get_game_db()
        point = database.create_save_point(game, user, previous)
        path, payload = f"/api/games/{game}/{route}", action(route)
        headers = {BRANCH: "original"} if mode == "bound" else {}
        async with client(user) as api:
            committed = await api.post(path, json=payload, headers=headers)
            assert committed.status_code == 200 and "event: error" not in committed.text
            owner.game_loop._daily_postprocessor.shutdown(wait=True)
            count = len(provider[0])
            if daily and route.startswith("choice"):
                # Summary and world extraction run once each. Entities may be cached.
                assert owner.game_loop.player_state.day_history[-1]["postprocessing_status"] == "complete"
                assert count in (2, 3)
            source, _ = SavePointRepository().select_save_point(point, user)
            if cursor is not None:
                headers["Last-Event-ID"] = cursor

            # A second connection rewinds while the admission or receipt read still
            # sees its original SQLite snapshot. Weekly replay also loads the slot
            # and SSE verifies the saved continuation before sending it.
            weekly = not daily and "choice" in route
            remaining = 1 if lookup == "admission" else 2 + int(weekly) + int(weekly and cursor is not None)
            if mode == "legacy_cold":
                session_store.remove(game, user)
                # The initial restore loads the save before checking its branch.
                remaining += 1

            def restore(conn, cursor, statement, *args):
                nonlocal remaining
                if "FROM game_states" not in statement:
                    return
                remaining -= 1
                if remaining == 0:
                    assert database.save_game_progress(game, previous, restore=source)

            event.listen(engine, "after_cursor_execute", restore)
            try:
                result = await api.post(path, json=payload, headers=headers)
            finally:
                event.remove(engine, "after_cursor_execute", restore)
            assert previous.save_branch and len(provider[0]) == count
            if lookup == "admission":
                assert result.status_code == 409
            else:
                assert_stale_delivery(result, route)
            assert owner.retired and session_store.get(game, user) is None
            if sink is not None:
                events = [json.loads(line) for line in sink.getvalue().splitlines()]
                jobs = [row for row in events if row["event"] == "story_delivery"]
                waits = [row for row in events if row["event"] == "story_wait"]
                assert [row["outcome"] for row in jobs] == ["delivered"]
                assert [row["outcome"] for row in waits] == ["delivered", "failed"]
                assert waits[1]["source"] == "replayed"
            current = await api.get(f"/api/games/{game}")
            try:
                assert current.json()["player_state"]["save_branch"] == previous.save_branch
                assert snapshots(game)[-1]["save_branch"] == previous.save_branch
            finally:
                session_store.get(game, user).game_loop.shutdown()


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("route,cursor,provider", [
    ("rewrite", None, EDIT), ("rewrite-stream", None, EDIT), ("regenerate", None, GENERATION),
    ("regenerate-stream", None, GENERATION), ("regenerate-stream", 0, GENERATION),
], indirect=["provider"])
async def test_unbound_receipt_superseded_during_delivery(request, daily, cold, route, cursor, provider):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(daily) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            owner = session_store.get(game, user)
            loop = owner.game_loop
            previous = loop.player_state.model_copy(deep=True)
            database = get_game_db()
            point = database.create_save_point(game, user, previous)
            op = str(uuid4())
            payload = action("rewrite")
            path = f"/api/games/{game}/{route}"
            editing = route.startswith("rewrite")
            if editing:
                accepted = await api.post(
                    f"/api/games/{game}/rewrite", json=payload, headers={BRANCH: branch},
                )
                assert accepted.status_code == 200
            else:
                digest = story_source_digest(loop.current_event, branch)
                assert completed(await regenerate(api, game, op, source=digest))["revision"] == 4
            loop._daily_postprocessor.shutdown(wait=True)
            calls = len(provider[0])
            source, _ = SavePointRepository().select_save_point(point, user)
            if cold:
                session_store.remove(game, user)

            # For edits the second read is the receipt after admission. Regeneration
            # reads the receipt once in the worker and again before the first frame.
            remaining = 2
            lookup = "FROM game_states" if editing else "SELECT regeneration_receipts.result_digest"

            def restore(conn, cursor, statement, *args):
                nonlocal remaining
                if lookup in statement:
                    remaining -= 1
                    if remaining == 0:
                        assert database.save_game_progress(game, previous, restore=source)

            event.listen(engine, "after_cursor_execute", restore)
            try:
                if editing:
                    result = await api.post(path, json=payload)
                else:
                    result = await regenerate(api, game, op, stream=route.endswith("-stream"), cursor=cursor)
            finally:
                event.remove(engine, "after_cursor_execute", restore)
            assert previous.save_branch != branch and snapshots(game)[-1]["save_branch"] == previous.save_branch
            assert len(provider[0]) == calls and session_store.get(game, user) is None
            if editing:
                assert_stale_delivery(result, route)
            else:
                stale(result)


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("cursor", [-1, 0])
async def test_regeneration_cursor_without_id_rechecks_branch_before_each_frame(request, daily, cursor, provider):
    engine = request.getfixturevalue("db_engine")
    with engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    with game_session(daily) as (game, user, _):
        async with client(user) as api:
            owner = session_store.get(game, user)
            previous = owner.game_loop.player_state.model_copy(deep=True)
            database = get_game_db()
            point = database.create_save_point(game, user, previous)
            assert completed(await regenerate(api, game, None))["revision"] == 4
            owner.game_loop._daily_postprocessor.shutdown(wait=True)
            source, _ = SavePointRepository().select_save_point(point, user)

            restored = False

            def restore(conn, cursor, statement, *args):
                nonlocal restored
                if not restored and "FROM game_states" in statement and "JSON_EXTRACT" not in statement:
                    restored = True
                    assert database.save_game_progress(game, previous, restore=source)

            event.listen(engine, "after_cursor_execute", restore)
            try:
                result = await regenerate(api, game, None, cursor=cursor)
            finally:
                event.remove(engine, "after_cursor_execute", restore)
            assert previous.save_branch and len(provider[0]) == 3
            stale(result)
            assert owner.retired


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("provider", [(("", "stop"),)], indirect=True)
async def test_regeneration_failure_superseded_before_delivery(daily, stream, provider):
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        loop = owner.game_loop
        async with client(user) as api:
            with before_provider_reply(loop, lambda: rewind_on_other_worker(game, user, loop)):
                result = await regenerate(api, game, str(uuid4()), stream=stream)
            assert provider[0] and snapshots(game)[-1]["save_branch"]
            stale(result)
            assert owner.retired


@pytest.mark.parametrize("daily,route", [
    (True, "rewrite"), (False, "rewrite-stream"),
    (False, "choice-sync"), (False, "choice"),
    (False, "custom-choice-sync"), (False, "custom-choice"),
])
@pytest.mark.parametrize("provider", [(("", "stop"),)], indirect=True)
async def test_bound_delivery_supersedes_provider_failure_after_remote_restore(daily, route, provider):
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        loop = owner.game_loop
        async with client(user) as api:
            with before_provider_reply(loop, lambda: rewind_on_other_worker(game, user, loop)):
                result = await api.post(
                    f"/api/games/{game}/{route}", json=action(route), headers={BRANCH: "original"}
                )
            assert provider[0] and snapshots(game)[-1]["save_branch"]
            assert_stale_delivery(result, route)
            assert owner.retired


@pytest.mark.parametrize("route,provider", [("rewrite", EDIT), ("rewrite-stream", EDIT)], indirect=["provider"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_bound_delivery_keeps_the_replacement_owner_during_the_last_branch_read(
    request, route, provider, legacy,
):
    engine = request.getfixturevalue("db_engine")
    with game_session(True) as (game, user, _):
        owner = session_store.get(game, user)
        path, payload = f"/api/games/{game}/{route}", action(route)
        headers = {} if legacy else {BRANCH: "original"}
        fresh = GameLoop(language="zh")
        async with client(user) as api:
            first = await api.post(path, json=payload, headers=headers)
            assert first.status_code == 200 and "event: error" not in first.text
            fresh.load_game(get_game_db().load_saved_game(game, user), resume_workers=False)
            before = snapshots(game)
            reads = []

            def replace_owner(conn, cursor, statement, *args):
                if "FROM game_states" in statement:
                    reads.append(statement)
                    if len(reads) == 3:
                        assert session_store.put(game, fresh, user_id=user) is owner

            event.listen(engine, "after_cursor_execute", replace_owner)
            try:
                result = await api.post(path, json=payload, headers=headers)
                assert_stale_delivery(result, route)
                assert len(reads) == 3 and "JSON_EXTRACT" in reads[-1]
                assert owner.game_loop is fresh and not owner.retired
                assert len(provider[0]) == 2 and snapshots(game) == before
            finally:
                event.remove(engine, "after_cursor_execute", replace_owner)
                fresh.shutdown()


@pytest.mark.parametrize("daily,route,provider", [
    (True, "choice", REGULAR),
    (True, "choice-sync", REGULAR),
    (False, "choice", REGULAR),
    (False, "custom-choice", CUSTOM_REPLY),
    (False, "custom-choice-sync", CUSTOM_REPLY),
    (True, "rewrite", EDIT),
    (True, "rewrite-stream", EDIT),
    (True, "regenerate", GENERATION),
    (True, "regenerate-stream", GENERATION),
], indirect=["provider"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_busy_branch_read_keeps_receipt_and_reports_retryable_stream_error(
    request, daily, route, provider, legacy,
):
    await _busy_choice_or_branch_read(request, daily, route, provider, legacy)


@pytest.mark.parametrize("daily,route,provider", [
    (True, "choice", REGULAR),
    (True, "choice-sync", REGULAR),
    (False, "choice", REGULAR),
    (False, "choice-sync", REGULAR),
    (False, "custom-choice", CUSTOM_REPLY),
    (False, "custom-choice-sync", CUSTOM_REPLY),
], indirect=["provider"])
@pytest.mark.parametrize("history", ["game_states", "games"])
async def test_busy_legacy_menu_lookup_preserves_committed_receipt(
    request, daily, route, provider, history,
):
    await _busy_choice_or_branch_read(request, daily, route, provider, True, history=history)


async def _busy_choice_or_branch_read(request, daily, route, provider, legacy, *, history=None):
    sink = request.getfixturevalue("delivered") if "choice" not in route else None
    engine = request.getfixturevalue("db_engine")
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        path, payload = f"/api/games/{game}/{route}", action(route)
        async with client(user) as api:
            stream = route in ("choice", "custom-choice", "rewrite-stream", "regenerate-stream")
            operation = str(uuid4())
            digest = None if legacy else story_source_digest(owner.game_loop.current_event)
            # Sync regeneration checks the branch once more when reserving the ID.
            delivery_read = 1 if history else (3 if route == "regenerate" else 2)

            async def submit(*, replay=False):
                if route.startswith("regenerate"):
                    return await regenerate(
                        api, game, operation, stream=stream, source=digest,
                        cursor=0 if stream and replay else None,
                    )
                return await api.post(path, json=payload, headers={} if legacy else {BRANCH: "original"})

            first = await submit()
            assert first.status_code == 200 and (not stream or "event: complete" in first.text)
            owner.game_loop._daily_postprocessor.shutdown(wait=True)
            calls, saved = len(provider[0]), snapshots(game)
            lock = engine.raw_connection()
            reads = 0

            def block_delivery(connection, cursor, statement, parameters, *args):
                nonlocal reads
                # The history scan also extracts save_branch. Lock exactly
                # the requested read, keeping the branch check independent.
                table = history or "game_states"
                menu_read = "current_event_data" in str(parameters)
                if (
                    f"FROM {table}" in statement and "JSON_EXTRACT" in statement
                    and menu_read == bool(history)
                ):
                    reads += 1
                    if reads == delivery_read:
                        connection.connection.driver_connection.execute("PRAGMA busy_timeout=10")
                        lock.execute("BEGIN EXCLUSIVE")

            event.listen(engine, "before_cursor_execute", block_delivery)
            try:
                blocked = await submit(replay=True)
            finally:
                event.remove(engine, "before_cursor_execute", block_delivery)
                lock.rollback()
                lock.close()

            assert reads == delivery_read
            if stream:
                assert blocked.text.count("event: error") == 1
                assert '"status": 503' in blocked.text and '"retryable": true' in blocked.text
            else:
                assert blocked.status_code == 503
            assert not any(part in blocked.text for part in (
                "event: story", "event: complete", "SELECT", "locked", "STALE_EVENT_REVISION",
            ))
            assert session_store.get(game, user) is owner and not owner.retired
            retry = await submit(replay=True)
            assert retry.status_code == 200 and (not stream or "event: complete" in retry.text)
            assert (len(provider[0]), snapshots(game)) == (calls, saved)
            if sink is not None:
                events = [json.loads(line) for line in sink.getvalue().splitlines()]
                jobs = [row for row in events if row["event"] == "story_delivery"]
                waits = [row for row in events if row["event"] == "story_wait"]
                assert [row["outcome"] for row in jobs] == ["delivered"]
                assert [row["outcome"] for row in waits] == ["delivered", "failed", "delivered"]


@pytest.mark.parametrize("daily,route,provider,step", [
    (daily, route, response, step)
    for daily, route, whole, response in ACTIONS
    for step in ("provider", "flush")
    # Daily choices commit before optional provider-based enrichment.
    if not whole and (step == "flush" or route.startswith("rewrite") or not daily)
], indirect=["provider"])
async def test_no_commit_when_cache_is_retired_before_publication(daily, route, provider, step):
    import asyncio
    from threading import Event

    from sqlalchemy.orm import Session
    from src.database.models import GameState

    _, entered, release = provider
    with game_session(daily) as (game, user, _):
        path = f"/api/games/{game}"
        old = session_store.get(game, user)
        before = snapshots(game)

        def pause_write(db, _):
            if any(isinstance(row, GameState) and row.game_id == game for row in db.new):
                entered.set()
                assert release.wait(8)

        if step == "flush":
            entered, release = Event(), Event()
            event.listen(Session, "after_flush", pause_write)
        else:
            release.clear()
        async with client(user) as api:
            task = asyncio.create_task(api.post(
                f"{path}/{route}", json=action(route), headers={BRANCH: "original"},
            ))
            try:
                try:
                    assert await asyncio.to_thread(entered.wait, 6)
                    cleared = await api.post(f"{path}/clear-cache")
                    assert cleared.status_code == 200 and old.retired
                    if step == "provider":
                        assert (await api.get(path)).json()["current_event"]["revision"] == 3
                finally:
                    release.set()
                    response = await task
                assert response.status_code == 409 or "event: error" in response.text
                assert "event: complete" not in response.text and "event: story" not in response.text
                assert snapshots(game) == before
                assert (await api.get(path)).json()["current_event"]["revision"] == 3
            finally:
                if step == "flush":
                    event.remove(Session, "after_flush", pause_write)
                active = session_store.get(game, user)
                if active:
                    active.game_loop.shutdown()
