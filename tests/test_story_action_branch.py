"""Bind the first choice/edit to the branch that supplied the readable event."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from src.api.session_store import session_store
from src.database.singletons import get_game_db
from tests.story_commit_fixture import GENERATION, OPTIONS_REPLY, ORIGINAL, REWRITE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, install_newer, snapshots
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
            session_store.put(game, old_loop, user_id=user, language="zh")
            before = snapshots(game)
            for tag in ("original", branch):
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
