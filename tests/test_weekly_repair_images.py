"""Menu repair can replace a short story without going through the editor."""

import json

import pytest

from config.feature_flags import set_feature
from src.ai.models import GameEvent
from src.api.deps import create_token
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.database.models import SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.game.story_scene_version import mark_scene_replacement
from src.services.image.scene_source import scene_source
from tests.test_story_delivery_metrics import game  # noqa: F401
from tests.test_story_delivery_metrics import JUDGE, OPTIONS, STORY, origin, snapshot

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("game")]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", ["edited", "keyed", "legacy", "mirror", "missing"])
@pytest.mark.parametrize("replace", [False, True])
def test_weekly_repair_keeps_illustrations_only_for_the_same_prose(client, stream, source, replace):
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", False)
    prose = "于谦查看山间小路。" if replace else STORY
    generated = source == "missing" or (replace and source != "mirror")
    replies = [STORY, JUDGE, OPTIONS] if generated else [OPTIONS]
    edited = source in ("edited", "mirror", "missing")
    with origin(*replies, day=None, delay_reply=(0, 0)) as (loop, gid, user, calls):
        auth = {"Authorization": f"Bearer {create_token(user)}"}
        game_path = f"/api/games/{gid}"
        images = f"/api/images/scene/{gid}/0?week=0&stage=event&lookup_only=true"
        chapter = GameEvent(
            event_description=prose, revision=8 if edited else 1,
            options=json.loads(OPTIONS)["options"],
        ).model_dump()

        def reopen():
            session_store.remove(gid, user)
            loop.load_game(snapshot(gid, user), resume_workers=False)
            session_store.put(gid, loop, user_id=user, language="zh")

        def visible():
            lookup = client.get(images, headers=auth)
            gallery = client.get(f"/api/images/scenes/{gid}", headers=auth)
            assert gallery.status_code == 200
            assert lookup.status_code in (200, 404)
            if lookup.status_code == 200:
                assert lookup.json()["scene_id"] == image_id and gallery.json()["total"] == 1
                return True
            assert gallery.json()["total"] == 0
            return False

        try:
            state = loop.player_state
            state.current_event_data = chapter
            state.scene_versions["2:1"] = "unrelated"
            if edited:
                mark_scene_replacement(state)
            assert get_game_db().save_game_progress(gid, state)
            reopen()
            prior = scene_source(snapshot(gid, user), 0, 0)
            with SessionLocal() as db:
                image = SceneImage(
                    game_id=gid, week=0, round_number=0, stage="event",
                    source_key=None if source == "legacy" else prior.key,
                    scene_description="山路", final_prompt="mountain path",
                    storage_path=f"{gid}/scene/road.png", storage_type="local",
                )
                db.add(image)
                db.commit()
                image_id = image.scene_id
            assert visible()
            partial = dict(chapter, options=[])
            if source == "mirror":
                partial["event_description"] = ""
                loop.player_state.last_round_full_story = STORY
            elif source == "missing":
                del partial["event_description"]
            loop.player_state.current_event_data = partial
            assert get_game_db().save_game_progress(gid, loop.player_state)
            reopen()
            if source not in ("mirror", "missing"):
                assert visible()
            result = (
                client.get(game_path + "/event", headers=auth) if stream
                else client.post(game_path + "/event-sync", headers=auth)
            )
            assert result.status_code == 200 and len(calls) == len(replies)
            saved = snapshot(gid, user)
            menu = saved["current_event_data"]
            assert menu["options"] and menu["event_id"] in result.text
            updated = scene_source(saved, 0, 0)
            assert updated.story_text == STORY and (updated.story_text != prior.story_text) == replace
            assert visible() != replace
            assert (updated.key != prior.key) == replace
            assert saved["scene_versions"]["2:1"] == "unrelated"
            assert loop.player_state.scene_versions == saved["scene_versions"]
            reopen()
            assert client.post(game_path + "/event-sync", headers=auth).json() == menu
            assert visible() != replace and len(calls) == len(replies)
            with SessionLocal() as db:
                assert db.get(SceneImage, image_id) is not None
        finally:
            session_store.remove(gid, user)
