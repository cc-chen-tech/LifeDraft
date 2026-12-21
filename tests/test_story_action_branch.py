"""Bind the first choice/edit to the branch that supplied the readable event."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi import Request
from sqlalchemy import event

from src.api.routers.story import rewrite_story_stream
from src.api.schemas import RewriteStoryRequest
from src.api.session_store import session_store
from src.database.save_point_repository import SavePointRepository
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from tests.story_commit_fixture import GENERATION, OPTIONS_REPLY, ORIGINAL, REWRITE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import before_provider_reply, client, install_newer, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_regeneration_receipts import game_session
from tests.test_regeneration_receipts import provider as receipt_provider
from tests.test_weekly_choice_authority import CUSTOM, EFFECTS, SUMMARY

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider
BRANCH = "X-Story-Source-Branch"
REGULAR = (*GENERATION[:2], *([SUMMARY] * 7))
EDIT = ((REWRITE, "stop"), OPTIONS_REPLY)
REVIEWED_EDIT = (EDIT[0], GENERATION[1], OPTIONS_REPLY)
ACTIONS = [
    (daily, route, False, REGULAR)
    for daily in (True, False)
    for route in ("choice-sync", "choice")
] + [
    (False, route, False, (EFFECTS, *REGULAR))
    for route in ("custom-choice-sync", "custom-choice")
] + [
    (daily, route, whole, REVIEWED_EDIT if not daily and route == "rewrite-stream" else EDIT)
    for daily in (True, False)
    for route in ("rewrite", "rewrite-stream")
    for whole in (False, True)
]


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
                response = await tab.post(
                    f"{path}/{route}", json=action(route, whole), headers={BRANCH: "original"}
                )
                assert (len(requests), len(snapshots(game)) - len(before)) == (0, 0)
                assert response.status_code == 409 and snapshots(game) == before


@pytest.mark.parametrize("daily,route,whole,provider", [
    (True, "choice-sync", False, REGULAR),
    (False, "custom-choice", False, (EFFECTS, *REGULAR)),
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
            for tag in ("original", branch):
                session_store.put(game, old_loop, user_id=user, language="zh")
                response = await api.post(
                    f"/api/games/{game}/{route}", json=action(route, whole), headers={BRANCH: tag}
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
            replay = await api.post(path, json=payload, headers=headers)
            assert replay.status_code == 200
            if stream:
                assert "event: complete" in replay.text
            assert snapshots(game) == after and len(requests) == count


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
            # Clients predating the new header remain compatible on a restored save.
            assert (await api.post(path, json=payload)).status_code == 200


async def test_cold_stale_request_does_not_publish_an_interrupted_generation_marker(provider):
    with game_session(True) as (game, user, _):
        async with client(user) as api, rewind(api, game, user):
            state = session_store.get(game, user).game_loop.player_state
            state.resume_view = {"phase": "generating", "story_text": ""}
            assert get_game_db().save_game_progress(game, state)
            session_store.remove(game, user)
            before = snapshots(game)
            response = await api.post(
                f"/api/games/{game}/choice-sync", json=action("choice-sync"), headers={BRANCH: "original"}
            )
            assert response.status_code == 409
            assert snapshots(game) == before and not provider[0]
            assert session_store.get(game, user) is None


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
    (False, "custom-choice-sync", (EFFECTS, *REGULAR)),
    (False, "custom-choice", (EFFECTS, *REGULAR)),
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
