"""Deterministic SDK/HTTP story responses and a real saved GameLoop session."""

import json
import random
from contextlib import contextmanager

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.models import GameEvent
from src.api.session_store import session_store
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_provider import provider

ORIGINAL = "于谦登上城楼。\n\n他伫立着久久没有说话。\n\n城外又传来一阵马蹄声。"
REWRITE = "于谦登上城楼。\n\n他展开一张旧舆图。\n\n城外又传来一阵马蹄声。"
PROSE = (
    "于谦推开北城门的木窗，重新展开那幅旧舆图。云层压得很低，巷口响起急促的脚步声。"
    "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
    "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
)
OPTIONS = [
    {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "持剑下楼查看", "effects": {"energy": -1}},
    {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
]
OPTIONS_REPLY = (json.dumps({"options": OPTIONS}, ensure_ascii=False), "stop")
GENERATION = ((PROSE, "stop"), ('{"issues":[],"should_retry":false}', "stop"), OPTIONS_REPLY)


def saved_event_origin(db, game_id):
    """Run direct backfill checks against a current, nonempty weekly event."""
    from src.game.round.entity_publication import EntityOrigin
    from src.services.image.scene_source import saved_scene_state, scene_source

    state = saved_scene_state(db, game_id)
    source = scene_source(state, 0, 0)
    assert source.story_text
    return EntityOrigin.capture(
        db, game_id, 0, 0, "event", state, source,
        state.get("save_branch") or "original", state.get("character_settings") or {},
    )


@pytest.fixture
def isolated_story_settings(monkeypatch, db_engine):
    monkeypatch.setenv("ENABLE_SAVE_POINT_CONFIRMATION", "1")
    # Production uses the same session factory across the API and worker threads.
    monkeypatch.setitem(SessionLocal.kw, "bind", db_engine)
    monkeypatch.setenv("ENABLE_DAILY_RECOMMENDED_PREFETCH", "false")
    monkeypatch.setenv("ENABLE_DAILY_WORLD_PROJECTION_V1", "false")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    previous = random.getstate()
    random.seed(334)
    try:
        yield
    finally:
        random.setstate(previous)


@contextmanager
def saved_story(*responses, daily=True, current=True):
    user_id, game_id = _create_owned_fixture(language="zh", constraint_level="expert")
    state = PlayerState(
        player_name="于谦",
        age=25,
        life_vision="核实边关情况",
        character_settings={
            "name": "于谦",
            "era": {"year": 1421, "era_description": "明永乐十九年"},
            "age": {"age": 25},
            "relationships": {"key_people": []},
        },
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    state.current_event_data = GameEvent(
        event_description=ORIGINAL,
        options=OPTIONS,
        event_id="tower",
        revision=1,
        story_date="1421-04-11" if daily else "",
    ).model_dump()
    if not current:
        state.current_event_data = None
    db = get_game_db()
    assert db.save_game_progress(game_id, state)
    with provider(*responses) as (generator, requests, _):
        loop = GameLoop(language="zh", ai_generator=generator, quality_level="expert")
        loop.load_game(db.load_saved_game(game_id, user_id))
        session_store.put(game_id, loop, user_id=user_id, language="zh")
        try:
            yield game_id, user_id, loop, requests
        finally:
            session_store.remove(game_id, user_id)
            loop.shutdown()


@contextmanager
def refuse_write(game_id, *, delete_scene=False):
    engine = SessionLocal.kw["bind"]
    assert engine.dialect.name == "sqlite" and type(game_id) is int
    target = "DELETE ON scene_images WHEN OLD" if delete_scene else "INSERT ON game_states WHEN NEW"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TRIGGER reject_write_{game_id} BEFORE {target}.game_id = {game_id} "
            "BEGIN SELECT RAISE(ABORT, 'controlled write refusal'); END"
        )
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER reject_write_{game_id}")
