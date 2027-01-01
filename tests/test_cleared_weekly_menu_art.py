"""A previously published weekly menu may be missing again during restoration."""

from copy import deepcopy

import pytest
from fastapi import HTTPException, Request

from config.feature_flags import reset_features, set_feature
from src.ai.models import GameEvent
from src.api.routers.images import get_round_scene_image
from src.api.services.generation_snapshot import _saved_state
from src.api.session_store import session_store
from src.database.models import Game, GameState, SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import migrate_legacy_state
from src.game.game_loop import GameLoop
from src.game.story_scene_version import scene_version_key
from src.services.image.scene_source import saved_scene_state, scene_source

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def store(db_engine):
    previous = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=db_engine)
    set_feature("daily_timeline_v2", False)
    set_feature("daily_world_projection_v1", False)
    set_feature("daily_recommended_prefetch", False)
    try:
        yield get_game_db()
    finally:
        SessionLocal.configure(bind=previous)
        reset_features()
        db_engine.dispose()


def _archive(db, owner, lang, damage=""):
    zh = lang == "zh"
    body = "城门刚刚合上，巡夜人把令牌递给守卫。" if zh else "The watchman handed the guard a token as the gate closed."
    texts = ("出示令牌", "留在门外") if zh else ("Show the token", "Wait outside")
    game = Game(user_id=owner, language=lang, initial_state={})
    db.add(game)
    db.flush()
    published = GameEvent(
        event_id="new", revision=1, event_description=body,
        options=[dict(text=text, effects={"mood": 1}) for text in texts],
    ).model_dump()
    original = dict(published, event_id="old", revision=2, options=[])
    if damage in {"rollback", "cycle"}:
        original["event_id"] = published["event_id"]
    key = scene_version_key(original, None)
    image = SceneImage(
        game_id=game.game_id, week=2, round_number=1, stage="event", source_key=key,
        scene_description=body, final_prompt=body, storage_path="weekly.png", storage_type="local",
    )
    db.add(image)
    state = dict(week=2, current_round=1, age=25, scene_versions={"2:1": key})
    attempt = dict(state, current_event_data=original, resume_view={"phase": "generating"})
    if damage == "no_attempt":
        attempt.pop("resume_view")
    if damage == "branch":
        attempt["save_branch"] = "other"
    if damage == "slot":
        attempt["current_round"] = 2
    if damage == "changed_story":
        original["event_description"] += "!"
    if damage == "wrong_key":
        attempt["scene_versions"] = {"2:1": "0" * 64}
    _save(db, game.game_id, attempt)
    if damage in {"repeat", "cycle", "intermediate_duplicate", "intermediate_failed"}:
        intermediate = dict(deepcopy(published), event_id="intermediate")
        if damage == "intermediate_duplicate":
            intermediate["options"][1]["text"] = texts[0]
        prior = dict(state, current_event_data=intermediate)
        if damage == "intermediate_failed":
            prior["resume_view"] = {"phase": "failed"}
        _save(db, game.game_id, prior)
        _save(db, game.game_id, dict(state, current_event_data=dict(intermediate, options=[]),
                                     resume_view={"phase": "generating"}))
    if damage == "invalid_menu":
        published["options"] = published["options"][:1]
    labels = {
        "blank_label": " ", "zero_width": "\u200b", "punctuation": "？！",
        "duplicate": texts[1], "normalized_duplicate": texts[1] + "！",
    }
    if damage in labels:
        published["options"][0]["text"] = labels[damage]
    if damage in {"empty_effects", "null_effects"}:
        published["options"][0]["effects"] = {} if damage == "empty_effects" else None
    record = dict(state, current_event_data=published)
    if damage in {"generating", "failed", "regenerating"}:
        record["resume_view"] = {"phase": damage}
    if damage == "resume_empty":
        record["resume_view"] = {}
    if damage in {"wrong_date", "calendar_wrong_date"}:
        record["current_event_data"] = dict(published, story_date="2027-01-02")
    if damage != "unpublished":
        _save(db, game.game_id, record)
    if damage == "published_then_retry":
        _save(db, game.game_id, dict(record, resume_view={"phase": "generating"}))
    cleared = dict(published, options=[])
    if damage == "missing_options":
        del cleared["options"]
    if damage == "other_id":
        cleared["event_id"] = "unrelated"
    if damage == "revision":
        cleared["revision"] = 2
    if damage == "other_body":
        cleared["event_description"] += "!"
    return game.game_id, image, dict(state, current_event_data=cleared)


def _save(db, game, raw):
    db.add(GameState(game_id=game, week=2, age=25, state_json=raw))
    db.commit()


async def _picture(db, game, owner, number):
    request = Request({"type": "http", "method": "GET", "path": "/api/images/scene", "headers": []})
    try:
        result = await get_round_scene_image(
            request, game, number, 2, stage="event", lookup_only=True, db=db, user=owner,
        )
    except HTTPException as exc:
        assert exc.status_code == 404
        return None
    return result["scene_id"]


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("repair", ["single", "repeat", "calendar", "published_then_retry"])
async def test_cleared_menu_keeps_verified_art_during_conversion(store, db_session, sample_user, lang, repair):
    db, owner = db_session, sample_user.user_id
    game, image, raw = _archive(db, owner, lang, repair)
    assert await _picture(db, game, owner, 1) == image.scene_id
    if repair == "calendar":
        # A prior migration can already have a date and the original physical key.
        raw = migrate_legacy_state(raw)
        raw["scene_versions"]["2:1"] = image.source_key
    _save(db, game, raw)
    before = deepcopy(db.query(GameState.state_json).filter_by(game_id=game).all())
    visible = [await _picture(db, game, owner, 16 if repair == "calendar" else 1)]
    weekly = store.load_saved_game(game, owner)
    set_feature("daily_timeline_v2", True)
    loop = GameLoop(language=lang)
    try:
        loop.load_game(weekly, resume_workers=False)
        session_store.put(game, loop, user_id=owner)
        assert loop.player_state.timeline["day_index"] == 16
        visible.append(await _picture(db, game, owner, 16))
        snapshots = [weekly, loop.player_state.to_dict(), _saved_state(db, game).to_dict()]
        assert before == db.query(GameState.state_json).filter_by(game_id=game).all()
        assert store.save_game_progress(game, loop.player_state)
        db.expire_all()
        saved = store.load_saved_game(game, owner)
        loop.load_game(saved, resume_workers=False)
        snapshots.extend((saved, loop.player_state.to_dict(), saved_scene_state(db, game)))
        visible.append(await _picture(db, game, owner, 16))
        assert visible == [image.scene_id] * 3
        for snapshot in snapshots:
            source = scene_source(snapshot, 2, 1)
            assert source.includes(image) and not source.matches(None)
            assert snapshot["scene_versions"]["2:1"] == image.source_key
            assert snapshot["current_event_data"]["options"] == []
    finally:
        session_store.remove(game, owner)
        loop.shutdown()


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("damage", [
    "unpublished", "invalid_menu", "missing_options", "other_id", "other_body", "revision", "no_attempt",
    "blank_label", "branch", "slot", "changed_story", "wrong_key", "rollback",
    "zero_width", "punctuation", "duplicate", "normalized_duplicate", "empty_effects", "null_effects",
    "generating", "failed", "regenerating", "resume_empty", "wrong_date", "calendar_wrong_date",
    "cycle", "intermediate_duplicate", "intermediate_failed",
])
async def test_cleared_menu_cannot_borrow_same_slot_art(store, db_session, sample_user, lang, damage):
    from src.game.state import PlayerState

    db, owner = db_session, sample_user.user_id
    game, image, raw = _archive(db, owner, lang, damage)
    if damage == "calendar_wrong_date":
        raw = migrate_legacy_state(raw)
        raw["scene_versions"]["2:1"] = image.source_key
    _save(db, game, raw)
    weekly = store.load_saved_game(game, owner)
    assert await _picture(db, game, owner, 16 if damage == "calendar_wrong_date" else 1) is None
    set_feature("daily_timeline_v2", True)
    player = PlayerState.from_dict(weekly)
    assert store.save_game_progress(game, player)
    db.expire_all()
    saved = store.load_saved_game(game, owner)
    assert await _picture(db, game, owner, 16) is None
    for snapshot in (weekly, player.to_dict(), saved):
        assert not scene_source(snapshot, 2, 1).includes(image)
        assert "weekly_menu_art" not in snapshot["scene_versions"]
