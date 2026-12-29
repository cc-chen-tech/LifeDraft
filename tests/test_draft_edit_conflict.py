"""A profile or origin patch cannot undo a newer collection snapshot."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import event

from src.database.models import GameState, SessionLocal
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, db_engine, snapshots  # noqa: F401
from tests.test_origin_identity_refresh import _source
from tests.test_regeneration_receipts import game_session, provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("path", ["story-origin", "character-settings"])
@pytest.mark.parametrize("action", ["add", "remove", "delete_game"])
async def test_edit_requires_the_same_snapshot_after_a_concurrent_collection_save(
    language, path, action, request,
):
    remove = action == "remove"
    source, origin = _source(language)
    name = "顾桥" if language == "zh" else "June"
    body = (
        {"expected_revision": 1, "story_origin": origin}
        if path == "story-origin" else {"character_settings": {"occupation": {"occupation": "译员"}}}
    )
    with game_session(True, current=False, language=language, first_day=True) as (game, user, reload):
        db = get_game_db()
        assert db.save_game_progress(game, PlayerState.from_dict(source))
        live = reload().game_loop
        url = f"/api/games/{game}/{path}"
        collection = f"/api/collection/{game}/characters"
        async with client(user) as api:
            if remove:
                assert (await api.post(collection + "/create", json={"name": name})).status_code == 200
            # Pause after the read session releases its transaction. A second
            # real request can now commit without sharing the first connection.
            loaded, paused, resume = Event(), Event(), Event()

            def observe(_session, row):
                if isinstance(row, GameState) and row.game_id == game:
                    loaded.set()

            def pause(*_):
                if loaded.is_set() and not paused.is_set():
                    paused.set()
                    assert resume.wait(10)

            async def edit():
                async with client(user) as other:
                    return await other.patch(url, json=body)

            engine = SessionLocal.kw["bind"]
            event.listen(SessionLocal, "loaded_as_persistent", observe)
            event.listen(engine, "checkin", pause)
            try:
                with ThreadPoolExecutor(1) as executor:
                    pending = executor.submit(lambda: asyncio.run(edit()))
                    try:
                        assert await asyncio.to_thread(paused.wait, 5)
                        if action == "delete_game":
                            result = await api.delete(f"/api/games/{game}")
                        elif remove:
                            result = await api.delete(collection + "/" + name)
                        else:
                            result = await api.post(collection + "/create", json={"name": name})
                        assert result.status_code == 200
                        after = snapshots(game)
                    finally:
                        resume.set()
                    response = pending.result(timeout=10)
            finally:
                event.remove(engine, "checkin", pause)
                event.remove(SessionLocal, "loaded_as_persistent", observe)

            saved = db.load_saved_game(game, user)
            if action == "delete_game":
                assert response.status_code == 409
                assert saved is None and snapshots(game) == after == []
                return
            assert (name in saved["characters"]) == (not remove)
            assert (name in saved.get("collection_exclusions", {}).get("characters", [])) == remove
            assert response.status_code == 409
            assert snapshots(game) == after
            assert live.player_state.age == 28
            assert (name in live.player_state.characters) == (not remove)
            assert (name in reload().game_loop.player_state.characters) == (not remove)
            assert not request.getfixturevalue("provider")[0]
