"""Owned synthetic games, real SDK transport and persisted snapshots for manual edits."""

import json
from contextlib import contextmanager

from scripts.model_smoke import _create_owned_fixture
from src.ai.models import GameEvent
from src.api.deps import create_token
from src.api.services.session_service import session_service
from src.database.models import GameState, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_provider import provider

BEFORE = "于谦登上城楼。\n\n"
SELECTION = "他伫立着久久没有说话。"
AFTER = "\n\n城外又传来一阵马蹄声。"
ORIGINAL = BEFORE + SELECTION + AFTER
UPDATED = BEFORE + "他展开一张旧舆图。" + AFTER
OPTIONS = [
    {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "持剑下楼查看", "effects": {"energy": -1}},
    {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
]
OPTIONS_REPLY = json.dumps({"options": OPTIONS}, ensure_ascii=False)
EDIT = {
    "full_story": ORIGINAL,
    "segment_to_replace": SELECTION,
    "user_instruction": "写他如何查看舆图。",
    "event_id": "chapter-1",
    "revision": 1,
    "request_id": "edit-1",
    "language": "zh",
}


@contextmanager
def editing(*replies, daily=True, original=ORIGINAL, language="zh", legacy=False, week=2):
    db = get_game_db()
    user_id, game_id = _create_owned_fixture(language=language)
    state = PlayerState(player_name="于谦", age=25, week=week, character_settings={"name": "于谦"})
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    state.current_event_data = GameEvent(
        event_id="chapter-1",
        revision=1,
        story_date=state.timeline["current_date"] if daily else "",
        event_description=original,
        options=OPTIONS,
    ).model_dump()
    if legacy:
        state.current_event_data["story_text"] = original
        state.current_event_data["scene_id"] = "legacy-scene"
    assert db.save_game_progress(game_id, state)
    with provider(*[(reply, "stop") for reply in replies]) as (generator, calls, _):
        loop = GameLoop(language=language, ai_generator=generator, quality_level="expert")
        loop.game_id = game_id
        loop.load_game(db.load_saved_game(game_id, user_id))
        session_service.put(game_id, loop, user_id=user_id, language=language)
        try:
            yield loop, calls, {"Authorization": f"Bearer {create_token(user_id)}"}
        finally:
            current = session_service.get(game_id, user_id)
            session_service.remove(game_id, user_id=user_id)
            if current and current.game_loop is not loop:
                current.game_loop.shutdown()
            loop.shutdown()


def snapshots(game_id):
    with SessionLocal() as session:
        rows = session.query(GameState).filter_by(game_id=game_id).order_by(GameState.state_id)
        return [row.state_json for row in rows]


def sse(response):
    assert response.status_code == 200
    return [
        (
            chunk.splitlines()[-2].removeprefix("event: "),
            json.loads(chunk.splitlines()[-1].removeprefix("data: ")),
        )
        for chunk in response.text.strip().split("\n\n")
    ]
