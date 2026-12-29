"""Deterministic contracts for reconnectable gameplay session state."""

import time

from src.api.session_store import SESSION_TIMEOUT, GameLoopSession, SessionStore
import pytest

pytestmark = [pytest.mark.unit]


def test_sse_replay_keeps_tail_event_ids_after_cache_trimming() -> None:
    session = GameLoopSession(object(), game_id=7, user_id=3)

    for index in range(session.MAX_SSE_CACHE_SIZE + 2):
        assert session.cache_sse_chunk("chunk-{}".format(index)) == index

    assert session.get_cached_chunks_after(498) == [
        (499, "chunk-499"),
        (500, "chunk-500"),
        (501, "chunk-501"),
    ]
    assert session.get_cached_chunks_after(-1)[0] == (2, "chunk-2")

    session.clear_sse_cache()

    assert session.get_cached_chunks_after(-1) == []


def test_options_cache_requires_matching_story_and_resets_prefetch_lifecycle() -> None:
    session = GameLoopSession(object(), game_id=8)
    options = [{"id": "investigate", "text": "Inspect the letter"}]

    session.set_cached_options(
        week=4,
        round_num=2,
        options=options,
        story_content="first story",
    )

    assert session.get_cached_options(4, 2, "first story") == options
    assert session.get_cached_options(4, 2, "rewritten story") is None
    assert session.is_prefetching_options() is False

    session.start_prefetching_options()
    assert session.is_prefetching_options() is True

    session.finish_prefetching_options()
    session.clear_options_cache()

    assert session.is_prefetching_options() is False
    assert session.get_cached_options(4, 2, "first story") is None


def test_store_isolates_owner_keys_preserves_cache_and_cleans_expired_sessions() -> (
    None
):
    store = SessionStore()
    first = store.put(15, object(), user_id=1)
    first.set_cached_options(week=1, round_num=1, options=[{"id": "a"}])

    second_owner = store.put(15, object(), user_id=2)
    updated = store.put(15, object(), user_id=1)

    assert SessionStore.make_key(15, 1) != SessionStore.make_key(15, 2)
    assert store.get(15, user_id=2) is second_owner
    assert updated is first
    assert updated.get_cached_options(1, 1) == [{"id": "a"}]
    assert store.get_user_sessions(1) == [first]

    updated.last_access = time.time() - SESSION_TIMEOUT - 1
    store._cleanup_interval = 0

    assert store.get(15, user_id=1) is None
    assert store.active_count == 1


def test_remove_game_sessions_invalidates_all_owners_for_one_game() -> None:
    from types import SimpleNamespace

    from src.api.session_store import SessionStore

    store = SessionStore()
    store.put(77, SimpleNamespace(), user_id=1)
    store.put(77, SimpleNamespace(), user_id=2)
    store.put(78, SimpleNamespace(), user_id=1)

    assert store.remove_game_sessions(77) == 2
    assert store.get_game_sessions(77) == []
    assert len(store.get_game_sessions(78)) == 1


@pytest.fixture
def attached_loops():
    from src.api.session_store import session_store
    from src.game.game_loop import GameLoop

    first, second, fresh = GameLoop(), GameLoop(), GameLoop()
    a = session_store.put(4701, first, user_id=41)
    b = session_store.put(4702, second, user_id=42)
    try:
        yield a, b, fresh
    finally:
        session_store.remove(4701, 41)
        session_store.remove(4702, 42)
        for loop in (first, second, fresh):
            loop.shutdown()
            client = loop.ai_generator.ai_client.client
            if client is not None:
                client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("case", ["busy", "period", "replace", "aba", "cancel"])
async def test_session_cleanup_waits_only_for_the_initial_owner(attached_loops, debug, case):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from src.api.routers.gameplay.summary import clear_session_for_debug
    from src.api.routers.games import clear_game_cache
    from src.api.session_store import session_store

    owner, reader, fresh = attached_loops
    first = owner.game_loop
    lock = first._period_commit_lock if case == "period" else owner.commit_lock
    ready, release = Event(), Event()

    def hold():
        with lock:
            ready.set()
            return release.wait(2)

    route = clear_session_for_debug if debug else clear_game_cache
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(hold)
        try:
            assert await asyncio.to_thread(ready.wait, 2)
            cleanup = asyncio.create_task(route(4701, user_id=41))
            await asyncio.sleep(0)  # Let the request bind its target before we change it.
            assert session_store.get(4702, 42) is reader
            if case == "cancel":
                cleanup.cancel()
            release.set()
            if case == "replace":
                assert session_store.remove(4701, 41)
                replacement = session_store.put(4701, first, user_id=41)
            elif case == "aba":
                session_store.put(4701, fresh, user_id=41)
                replacement = session_store.put(4701, first, user_id=41)
                assert replacement is owner
            else:
                replacement = owner if case == "cancel" else None

            if case == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await cleanup
            else:
                await cleanup
            assert held.result(timeout=2), "an unrelated session could not resume during a commit"
            assert session_store.get(4701, 41) is replacement
            assert session_store.get(4702, 42) is reader
        finally:
            release.set()


@pytest.mark.parametrize("period", [False, True])
def test_pending_and_cancelled_clears_leave_the_reader_pool_free(attached_loops, period):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from src.api.session_store import session_store

    owner, other, _ = attached_loops
    lock = owner.game_loop._period_commit_lock if period else owner.commit_lock
    ready, release = Event(), Event()

    def commit():
        with lock:
            ready.set()
            return release.wait(5)

    async def exercise():
        # Use a private loop so the one-worker limit cannot affect other tests.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        clears = [asyncio.create_task(session_store.clear_current(4701, 41)) for _ in range(2)]
        try:
            await asyncio.sleep(0)  # Both requests have reached the busy attachment.
            assert all(not task.done() for task in clears)
            read = asyncio.create_task(asyncio.to_thread(session_store.get, 4702, 42))
            served, _ = await asyncio.wait([read], timeout=1)
            for task in clears:
                task.cancel()
            for task in clears:
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert await asyncio.wait_for(read, timeout=1) is other
            assert served, "a pending clear must not monopolize the reader pool"
            assert await asyncio.wait_for(asyncio.to_thread(session_store.get, 4702, 42), 1) is other
        finally:
            release.set()

    with ThreadPoolExecutor(max_workers=1) as writer:
        held = writer.submit(commit)
        try:
            assert ready.wait(2)
            asyncio.run(exercise())
            assert held.result(timeout=1)
            assert session_store.get(4701, 41) is owner and not owner.retired
        finally:
            release.set()
