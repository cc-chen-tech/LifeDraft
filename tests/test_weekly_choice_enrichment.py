"""A late end-of-week worker must follow the committed branch, never its private draft."""

import json
from threading import Event

import pytest

from src.ai.system_prompts import get_system_prompt
from src.ai.story_exceptions import StoryContinuationFailure
from src.api.services.generation_snapshot import GenerationSnapshot
from src.api.services.weekly_choice import WeeklyChoice, settle_weekly_choice
from src.database.singletons import get_game_db
from tests.story_commit_fixture import PROSE, isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine, snapshots  # noqa: F401
from tests.test_regeneration_receipts import game_session, provider as week_endpoint  # noqa: F401
from tests.test_story_commit_boundaries import refuse_write

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


def _week_reply(body):
    system, user = [m["content"] for m in body["messages"]]
    if system == get_system_prompt("story_continuation", "zh"):
        return PROSE, "stop"
    reply = {
        "summary": "粮道通行。", "issues": [], "should_retry": False, "fact_updates": [],
        "event_concluded": True, "characters": [], "items": [], "landmarks": [],
        "bonus_effects": {}, "behavioral_traits": ["细致"],
    }
    if '"items"' in user:
        reply["items"] = [{"name": "铜印", "description": "守军交付的印信"}]
    if '"landmarks"' in user:
        reply["landmarks"] = [{"name": "北城门", "description": "粮道通向城外"}]
    return json.dumps(reply, ensure_ascii=False), "stop"


@pytest.mark.usefixtures("week_endpoint")
@pytest.mark.parametrize("week_endpoint", [_week_reply], indirect=True)
@pytest.mark.parametrize("case", ["advance", "retire", "refuse", "conflict", "year", "changed"])
def test_post_week_work_belongs_to_the_committed_session(case):
    database = get_game_db()
    with game_session(False) as (game, _, reload_session):
        session = reload_session()
        loop = session.game_loop
        state = loop.player_state
        state.current_round = state.rounds_per_week - 1
        if case == "year":
            state.week = 47
            state.weekly_summaries = [{"week": w, "summary": "守城。"} for w in range(47)]
            state.four_week_summaries = [{"week": w} for w in range(4, 48, 4)]
            state.round_history.append({
                "week": 47, "round": 1, "event_description": "于谦认真核查了其中一份粮草清单。",
                "choice": "登城", "story_continuation": "于谦让守军再把旧账本搬上城楼。",
            })
        assert database.save_game_progress(game, state)
        original = loop.current_event
        entered, release = Event(), Event()

        def pause_worker(request):
            if "提取其中的重要" in json.loads(request.content)["messages"][-1]["content"]:
                entered.set()
                assert release.wait(15)

        http = loop.ai_generator.ai_client.require_openai_client()._client
        http.event_hooks["request"].append(pause_worker)

        def settle():
            event = loop.current_event
            request = WeeklyChoice(
                event, option_index=0, event_id=event.event_id, revision=event.revision
            )
            return settle_weekly_choice(loop, game, session, request)

        try:
            if case == "refuse":
                with refuse_write(game), pytest.raises(StoryContinuationFailure):
                    settle()
                loop._daily_postprocessor.submit(lambda: None).result(timeout=5)
                assert not entered.is_set()
                assert not state.round_history and loop.current_event == original
                return
            assert settle()["need_weekly_summary"]
            assert entered.wait(5)
            assert not state.items and not state.landmarks
            if case == "retire":
                replacement = reload_session().game_loop
            elif case == "changed":
                edited = state.model_copy(deep=True)
                edited.round_history[-1]["story_continuation"] = "城门外风雨大作。"
                assert database.save_game_progress(game, edited)
            else:
                tx = GenerationSnapshot.start(loop, game, session)
                event = original.model_copy(update={"event_id": "gate"})
                tx.draft.current_event = event
                tx.draft.player_state.current_event_data = event.model_dump()
                tx.draft.player_state.resume_view = None
                if case == "conflict":
                    tx.draft.player_state.items["铜印"] = {"name": "铜印", "description": "已修复"}
                assert tx.save(tx.draft.player_state)
                assert not settle()["need_weekly_summary"]
            before = snapshots(game)
        finally:
            release.set()
            loop._daily_postprocessor.submit(lambda: None).result(timeout=10)
            http.event_hooks["request"].remove(pause_worker)
        if case == "retire":
            assert snapshots(game) == before and not replacement.player_state.items
            return
        if case == "changed":
            assert snapshots(game) == before and not state.items
            return
        assert len(state.round_history) == (3 if case == "year" else 2)
        if case == "conflict":
            assert state.items["铜印"]["description"] == "已修复"
        assert "铜印" in state.items and "北城门" in state.landmarks
        saved = database.load_game_state(game)
        assert saved["items"] == state.items and saved["landmarks"] == state.landmarks
        assert saved["round_history"] == before[-1]["round_history"]
        assert saved["resume_view"] == before[-1]["resume_view"]
        if case == "year":
            assert saved["four_week_summaries"][-1]["week"] == 48
            assert saved["yearly_summaries"][-1]["year"] == 1
            profile = saved["world_model_data"]["character_profiles"]["于谦"]
            assert profile["behavioral_traits"] == ["细致"]
            assert profile["last_updated_week"] == 48
