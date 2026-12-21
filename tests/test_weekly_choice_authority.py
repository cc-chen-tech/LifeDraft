"""Weekly continuation, durable replay and save conflicts with actual database transactions."""

import json

import pytest
from sqlalchemy import create_engine

from src.api.session_store import session_store
from src.database.models import Base
from src.database.singletons import get_game_db
from tests.story_commit_fixture import GENERATION, ORIGINAL, PROSE, saved_story
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.test_generation_snapshot_contract import (
    before_provider_reply,
    client,
    install_newer,
    snapshots,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]

CUSTOM = "沿着城墙查看粮道。"
NORMAL = {"option_index": 0, "event_id": "tower", "revision": 1}
EFFECTS = ('{"mood":1,"knowledge":0,"energy":0}', "stop")
SUMMARY = (
    '{"summary":"守军巡查了粮道。","fact_updates":[],"dynamic_facts":[],"facts":[],"event_concluded":true}',
    "stop",
)
ROUTES = ("choice", "choice-sync", "custom-choice", "custom-choice-sync")


@pytest.fixture
def db_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'weekly.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def weekly(route):
    parts = ([EFFECTS] if route.startswith("custom") else []) + [*GENERATION[:2], *([SUMMARY] * 7)]
    return saved_story(*parts, daily=False)


def choice(route):
    return {"custom_text": CUSTOM} if route.startswith("custom") else dict(NORMAL)


def result(response, route):
    assert response.status_code == 200
    if route.endswith("sync"):
        return response.json()
    assert "event: complete" in response.text
    return json.loads(response.text.split("event: complete\ndata: ")[-1].splitlines()[0])


def refused(response):
    assert response.status_code in (409, 503) or "event: error" in response.text
    assert "event: complete" not in response.text and "event: story" not in response.text
    assert "北城门" not in response.text


@pytest.mark.parametrize("route", ROUTES)
async def test_saved_weekly_choice_reconnects_to_the_same_receipt_only(route):
    with weekly(route) as (game_id, user, loop, calls):
        async with client(user) as api:
            url = f"/api/games/{game_id}/{route}"
            first = result(await api.post(url, json=choice(route)), route)
            assert first["story_continuation"] == PROSE and calls
            initial, used = snapshots(game_id), len(calls)
            assert len(initial) == 2 and loop.current_event is None
            headers = {} if route.endswith("sync") else {"Last-Event-ID": "0"}
            replay = await api.post(url, json=choice(route), headers=headers)
            assert result(replay, route) == first and "event: story" not in replay.text
            mismatch = (
                {"custom_text": "出城寻人。"}
                if route.startswith("custom")
                else {
                    **NORMAL,
                    "option_index": 1,
                }
            )
            refused(await api.post(url, json=mismatch, headers=headers))
            if route.startswith("choice"):
                for change in ({"event_id": "other"}, {"revision": 8}):
                    refused(await api.post(url, json={**NORMAL, **change}, headers=headers))
            assert len(calls) == used and snapshots(game_id) == initial


@pytest.mark.parametrize("route", ROUTES)
async def test_competing_session_publishing_during_continuation_never_loses_the_new_chapter(route):
    with weekly(route) as (game_id, user, loop, calls):
        newer = []

        def supersede():
            install_newer(game_id, loop)
            newer.extend(snapshots(game_id))

        with before_provider_reply(loop, supersede):
            async with client(user) as api:
                response = await api.post(f"/api/games/{game_id}/{route}", json=choice(route))
        assert calls and newer
        refused(response)
        assert snapshots(game_id) == newer
        assert loop.current_event.event_description == ORIGINAL
        assert not loop.player_state.round_history


@pytest.mark.parametrize("route", ROUTES)
async def test_refusal_to_save_a_choice_keeps_the_playable_weekly_event(route):
    from tests.test_story_commit_boundaries import refuse_write

    with weekly(route) as (game_id, user, loop, calls):
        before = snapshots(game_id)
        with refuse_write(game_id):
            async with client(user) as api:
                response = await api.post(f"/api/games/{game_id}/{route}", json=choice(route))
        assert calls
        refused(response)
        assert snapshots(game_id) == before and not loop.player_state.round_history
        assert loop.current_event.event_description == ORIGINAL


@pytest.mark.parametrize("route", ROUTES)
async def test_retired_owner_cannot_finish_a_choice_after_reloading_the_same_chapter(route):
    with weekly(route) as (game_id, user, loop, calls):
        before = snapshots(game_id)
        with before_provider_reply(loop, lambda: session_store.remove_game_sessions(game_id)):
            async with client(user) as api:
                response = await api.post(f"/api/games/{game_id}/{route}", json=choice(route))
        assert calls
        refused(response)
        assert snapshots(game_id) == before and loop.current_event.event_description == ORIGINAL


@pytest.mark.parametrize("route", ROUTES)
async def test_stale_chapter_is_rejected_before_continuation_cost(route):
    with weekly(route) as (game_id, user, loop, calls):
        install_newer(game_id, loop)
        before = snapshots(game_id)
        async with client(user) as api:
            response = await api.post(f"/api/games/{game_id}/{route}", json=choice(route))
        refused(response)
        assert not calls and snapshots(game_id) == before


@pytest.mark.parametrize("route", ["choice", "custom-choice"])
async def test_sync_and_reconnected_subscribers_wait_for_the_same_settlement(route):
    import asyncio
    from threading import Event

    with weekly(route) as (game_id, user, loop, calls):
        started = Event()
        released = Event()

        def pause_provider():
            started.set()
            assert released.wait(timeout=8)

        with before_provider_reply(loop, pause_provider):
            async with client(user) as api:
                path = f"/api/games/{game_id}/{route}"
                first = asyncio.create_task(api.post(f"{path}-sync", json=choice(route)))
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    assert loop.current_event.event_description == ORIGINAL
                    repeat = asyncio.create_task(
                        api.post(path, json=choice(route), headers={"Last-Event-ID": "-1"})
                    )
                    await asyncio.sleep(0)
                finally:
                    released.set()
                accepted, replay = await asyncio.gather(first, repeat)
                assert result(accepted, f"{route}-sync") == result(replay, route)
                assert replay.text.count("event: story") == 1
        assert calls and len(snapshots(game_id)) == 2
        assert len(loop.player_state.round_history) == 1


@pytest.mark.parametrize("route", ["choice", "custom-choice"])
async def test_acknowledged_or_different_choice_receipts_are_not_replayed(route):
    with weekly(route) as (game_id, user, loop, calls):
        async with client(user) as api:
            root = f"/api/games/{game_id}"
            first = await api.post(f"{root}/{route}", json=choice(route))
            assert result(first, route)["story_continuation"] == PROSE
            used = len(calls)
            other = "choice" if route.startswith("custom") else "custom-choice"
            refused(await api.post(f"{root}/{other}-sync", json=choice(other)))
            assert (await api.post(f"{root}/resume-view/acknowledge")).status_code == 200
            refused(await api.post(f"{root}/{route}-sync", json=choice(route)))
            assert len(calls) == used and loop.player_state.resume_view is None


@pytest.mark.parametrize("route", ["choice", "custom-choice"])
async def test_paused_subscriber_may_not_publish_the_previous_round_after_a_restore(route):
    from src.api.routers.gameplay.sse_helpers import stream_choice

    with weekly(route) as (game_id, user, loop, _calls):
        stream = stream_choice(
            loop,
            0,
            game_id,
            session_store.get(game_id, user),
            is_custom=route.startswith("custom"),
            custom_text=CUSTOM,
        )
        async for frame in stream:
            if "event: story" in frame:
                break
        else:
            pytest.fail("No committed story frame")
        install_newer(game_id, loop)
        remaining = "".join([frame async for frame in stream])
        assert "event: error" in remaining and "event: complete" not in remaining


async def test_recovered_receipt_cannot_restore_retired_effect_fields():
    with weekly("choice") as (game_id, user, loop, calls):
        async with client(user) as api:
            path = f"/api/games/{game_id}/choice-sync"
            first = result(await api.post(path, json=NORMAL), "choice-sync")
            receipt = loop.player_state.round_history[-1]["choice_result"]
            receipt["effects_applied"].update(wealth=900, unexpected=8)
            receipt["effects_requested"].update(wealth_ledger={"balance": 99})
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            used = len(calls)
            repeat = result(await api.post(path, json=NORMAL), "choice-sync")
            assert first == repeat and len(calls) == used


@pytest.mark.parametrize("route", ["custom-choice", "custom-choice-sync"])
@pytest.mark.parametrize("version", [
    {"event_id": "older", "revision": 1}, {"event_id": "tower", "revision": 9},
    {"event_id": "tower"}, {"revision": 1},
])
async def test_custom_action_for_another_version_cannot_start_or_replay(route, version):
    with weekly(route) as (game_id, user, loop, calls):
        async with client(user) as api:
            url = f"/api/games/{game_id}/{route}"
            before = snapshots(game_id)
            stale = {**choice(route), **version}
            refused(await api.post(url, json=stale))
            assert not calls and snapshots(game_id) == before and loop.current_event is not None
            current = {**choice(route), "event_id": "tower", "revision": 1}
            stored = result(await api.post(url, json=current), route)
            assert stored["story_continuation"] == PROSE
            after, used = snapshots(game_id), len(calls)
            headers = {} if route.endswith("sync") else {"Last-Event-ID": "0"}
            refused(await api.post(url, json=stale, headers=headers))
            assert result(await api.post(url, json=current, headers=headers), route) == stored
            assert snapshots(game_id) == after and len(calls) == used


@pytest.mark.parametrize("route", ["custom-choice", "custom-choice-sync"])
async def test_revised_weekly_action_requires_the_original_version(route):
    with weekly(route) as (game_id, user, loop, calls):
        loop.current_event.revision = 2
        loop.player_state.current_event_data["revision"] = 2
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        async with client(user) as api:
            url = f"/api/games/{game_id}/{route}"
            before = snapshots(game_id)
            refused(await api.post(url, json=choice(route)))
            assert not calls and snapshots(game_id) == before
            current = {**choice(route), "event_id": "tower", "revision": 2}
            assert result(await api.post(url, json=current), route)["story_continuation"] == PROSE
            used, after = len(calls), snapshots(game_id)
            refused(await api.post(url, json=choice(route)))
            assert len(calls) == used and snapshots(game_id) == after
