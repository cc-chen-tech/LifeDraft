"""Speculative illustrations remain private until an exact foreground match."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from src.ai.image_exceptions import ContentInspectionError
from src.services.image.scene_prefetch import (
    DailyScene,
    PreparedScene,
    RenderedScene,
    ScenePrefetch,
)

SCENE = DailyScene(17, 7, "2026-08-20", "雨后书店开门了。", {"era": "现代"}, "林默")
IMAGE = RenderedScene(b"image", "书店", "bookshop", [8])


@pytest.mark.parametrize(
    "change",
    [
        {"game_id": 18},
        {"day_index": 8},
        {"story_date": "2026-08-21"},
        {"story_text": "书店已经关门。"},
        {"character_settings": {"era": "古代"}},
        {"player_name": "林见微"},
    ],
)
def test_another_story_cannot_consume_a_prepared_scene(change):
    cache = ScenePrefetch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cache.submit(SCENE, pool, lambda: PreparedScene(8, IMAGE))
    assert cache.take(replace(SCENE, **change), lambda: 8) is None
    assert cache.take(SCENE, lambda: 8) == IMAGE
    assert cache.take(SCENE, lambda: 8) is None


@pytest.mark.parametrize("portrait", [None, 9])
def test_changed_or_removed_portrait_discards_prepared_scene(portrait):
    cache = ScenePrefetch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cache.submit(SCENE, pool, lambda: PreparedScene(8, IMAGE))
    assert cache.take(SCENE, lambda: portrait) is None


def test_early_choice_joins_running_render_and_repeated_submission_is_deduplicated():
    cache = ScenePrefetch()
    started = Event()
    finish = Event()
    calls = []

    def render():
        calls.append(True)
        started.set()
        assert finish.wait(3)
        return PreparedScene(8, IMAGE)

    with ThreadPoolExecutor(max_workers=2) as pool:
        cache.submit(SCENE, pool, render)
        assert started.wait(3)
        cache.submit(SCENE, pool, render)
        actual = pool.submit(cache.take, SCENE, lambda: 8)
        finish.set()
        assert actual.result(timeout=3) == IMAGE
    assert len(calls) == 1


def test_rejection_propagates_only_for_unchanged_portrait():
    cache = ScenePrefetch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cache.submit(SCENE, pool, lambda: PreparedScene(8, None))
    with pytest.raises(ContentInspectionError):
        cache.take(SCENE, lambda: 8)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cache.submit(SCENE, pool, lambda: PreparedScene(8, None))
    assert cache.take(SCENE, lambda: 9) is None


def test_transient_failure_does_not_prevent_foreground_generation():
    def fail():
        raise OSError("provider temporarily unavailable")

    cache = ScenePrefetch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cache.submit(SCENE, pool, fail)
    assert cache.take(SCENE, lambda: 8) is None
