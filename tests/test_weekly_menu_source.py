"""A serial number from another weekly page must never settle a different action."""

import json

import pytest

from config.feature_flags import set_feature
from src.ai.models import GameEvent
from src.api.deps import create_token
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from tests.test_story_delivery_metrics import game  # noqa: F401
from tests.test_story_delivery_metrics import (
    JUDGE, OPTIONS, STORY, _WEEKLY_SUMMARY, origin, snapshot,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("game")]
NEXT = (
    "于谦走到城北，路上有一道车辙。残雪间露出了一角青布，送信的人捡起来，小心地递给了他。"
    "余晖染红了城墙，营房的炊烟散进了树林。\n\n"
    "他查验过印信，把东西收进衣襟，又嘱咐部下将账册送去库房，准备亲自去探访布庄。"
)
SETTLEMENT = [STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY]
EFFECTS = '{"mood":1,"energy":0,"knowledge":0}'


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("source", ["first", "next_round", "next_week", "one_left", "receipt", "later_slot"])
def test_bind_weekly_action_to_the_page_that_offered_it(client, stream, custom, source):
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", False)
    advancing = source in ("next_round", "next_week")
    setup = []
    if advancing:
        setup = SETTLEMENT + ([_WEEKLY_SUMMARY] * 3 if source == "next_week" else [])
        setup += [NEXT, JUDGE, OPTIONS]
    replies = setup + ([EFFECTS] if custom else []) + SETTLEMENT
    with origin(*replies, day=None, delay_reply=(0, 0)) as (loop, gid, user, calls):
        path = f"/api/games/{gid}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        options = json.loads(OPTIONS)["options"]
        options[0]["text"] = "保持城门关闭"
        original = GameEvent(event_description=STORY, options=options).model_dump()
        bare = {"custom_text": "登上城墙，查明缘由。"} if custom else {"option_index": 0}
        route = path + ("/custom-choice" if custom else "/choice") + ("" if stream else "-sync")

        def load(menu):
            loop.player_state.current_event_data = menu
            assert get_game_db().save_game_progress(gid, loop.player_state)
            session_store.remove(gid, user)
            loop.load_game(snapshot(gid, user), resume_workers=False)
            session_store.put(gid, loop, user_id=user, language="zh")
            response = client.post(path + "/event-sync", headers=headers)
            assert response.status_code == 200
            return response.json()

        def submit(payload, *, accepted):
            response = client.post(route, headers=headers, json=payload)
            if stream:
                assert ("event: complete" if accepted else "event: error") in response.text
                if not accepted:
                    assert "event: complete" not in response.text and "event: story" not in response.text
            else:
                assert response.status_code == (200 if accepted else 409)

        try:
            if source == "next_week":
                loop.player_state.current_round = 2
            elif source == "later_slot":
                loop.player_state.week = 2
            current = load(original)
            assert current == original and not calls
            if advancing:
                action = {"option_index": 0, "event_id": current["event_id"], "revision": 1}
                assert client.post(path + "/choice-sync", headers=headers, json=action).status_code == 200
                assert client.post(path + "/resume-view/acknowledge", headers=headers).status_code == 200
                current = client.post(path + "/event-sync", headers=headers).json()
            elif source == "one_left":
                current = load(dict(original, options=original["options"][1:2]))
            if advancing or source == "one_left":
                assert current["options"][0]["text"] != original["options"][0]["text"]
            assert current["revision"] == 1 and len(calls) == len(setup)
            before = snapshot(gid, user)
            if source not in ("first", "receipt"):
                submit(bare, accepted=False)
                assert snapshot(gid, user) == before and len(calls) == len(setup)
            bound = {**bare, "event_id": current["event_id"], "revision": current["revision"]}
            active = bare if source == "first" else bound
            submit(active, accepted=True)
            after = snapshot(gid, user)
            choice = bare["custom_text"] if custom else current["options"][0]["text"]
            assert after["decision_history"][-1]["choice"] == choice and len(calls) == len(replies)
            if source != "first":
                submit(bare, accepted=False)
            submit(active, accepted=True)
            assert snapshot(gid, user) == after and len(calls) == len(replies)
        finally:
            session_store.remove(gid, user)
