"""Provider-free contracts for choice SSE streaming state transitions."""

import json
from typing import Optional, Tuple

import pytest

from src.api.routers.gameplay.sse_helpers import stream_choice
from src.api.session_store import session_store
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401

pytestmark = [pytest.mark.unit]


def _event_type_and_payload(frame: str) -> Tuple[str, Optional[int], object]:
    lines = frame.strip().splitlines()
    event_type = next(
        line.removeprefix("event: ") for line in lines if line.startswith("event: ")
    )
    event_id = next(
        (int(line.removeprefix("id: ")) for line in lines if line.startswith("id: ")),
        None,
    )
    payload = json.loads(
        next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
    )
    return event_type, event_id, payload


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_choice_stream_uses_only_the_confirmed_receipt_for_replay() -> None:
    from tests.story_commit_fixture import PROSE
    from tests.test_weekly_choice_authority import weekly

    with weekly("choice") as (game_id, user, loop, calls):
        session = session_store.get(game_id, user)
        events = [
            _event_type_and_payload(frame)
            async for frame in stream_choice(loop, 0, game_id, session, event_id="tower", revision=1)
        ]
        assert events[0] == ("status", None, {"phase": "preparing"})
        assert events[-2] == ("story", 0, PROSE)
        assert events[-1][0] == "complete"
        used = len(calls)
        session.cache_sse_chunk("unrelated")
        replay = [
            _event_type_and_payload(frame)
            async for frame in stream_choice(
                loop, 0, game_id, session, last_event_id=-1, event_id="tower", revision=1
            )
        ]
        assert replay[-2:] == events[-2:]
        assert all("unrelated" not in str(frame) for frame in replay)
        assert len(calls) == used


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_choice_stream_does_not_replay_cached_prose_on_a_new_request() -> None:
    from tests.story_commit_fixture import saved_story

    with saved_story(daily=False) as (game_id, user, loop, calls):
        session = session_store.get(game_id, user)
        session.cache_sse_chunk("stale-story")
        frames = [frame async for frame in stream_choice(loop, 0, game_id, session, last_event_id=-1)]
        assert _event_type_and_payload(frames[-1])[0] == "error"
        assert not calls and all("stale-story" not in frame for frame in frames)


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_daily_choice_stream_installs_postprocess_persistence() -> None:
    from src.database.singletons import get_game_db
    from src.services.entity_recognition_service import clear_entity_recognition_cache
    from tests.story_commit_fixture import saved_story
    from tests.test_daily_prefetch_commit import ENRICHMENT

    clear_entity_recognition_cache()
    with saved_story(*([ENRICHMENT] * 3)) as (game_id, user_id, loop, calls):
        frames = [
            frame async for frame in stream_choice(
                loop, 0, game_id, session_store.get(game_id, user_id),
                event_id="tower", revision=1,
            )
        ]
        loop._daily_postprocessor.shutdown(wait=True)
        assert _event_type_and_payload(frames[-1])[0] == "complete"
        latest = get_game_db().load_saved_game(game_id, user_id)
        assert latest["day_history"][0]["postprocessing_status"] == "complete"
        assert latest["day_history"][0]["event_id"] == "tower"
        assert len(calls) == 3
