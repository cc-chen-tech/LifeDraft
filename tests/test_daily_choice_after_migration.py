"""A weekly scene marker must not make later daily prose disposable."""

import pytest

from config.feature_flags import set_feature
from src.ai.system_prompts import get_system_prompt
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.pending_weekly_scene import pending_weekly_scene
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import GENERATION, OPTIONS_REPLY, PROSE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_projected_daily_choice import projected_menu, SOURCE
from tests.test_regeneration_receipts import provider as receipt_provider
from tests.test_story_action_branch import REGULAR, action, SUMMARY

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider


def _answer(request):
    system = request["messages"][0]["content"]
    if system == get_system_prompt("option_generator"):
        return OPTIONS_REPLY
    if system in [get_system_prompt(k) for k in ("weekly_summary", "four_week_summary", "yearly_summary")]:
        return SUMMARY
    try:
        return REGULAR(request)
    except (KeyError, ValueError):
        if request.get("response_format", {}).get("type") == "json_object":
            return OPTIONS_REPLY
        return GENERATION[0]


@pytest.mark.parametrize("provider", [_answer], indirect=True)
@pytest.mark.parametrize("slot", [0, 1, 2])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protect", [True, False])
@pytest.mark.parametrize("damage", ["empty", "mismatch", "missing"])
async def test_keep_later_story_and_use_only_its_proven_menu(
    provider, slot, stream, protect, damage,
):
    requests, _, _ = provider
    with projected_menu(slot) as (game, user, loop, _, reload_session):
        set_feature("protect_narrative_candidates", protect)
        day = loop.player_state.timeline["day_index"]
        url = f"/api/games/{game}"
        async with client(user) as api:
            result = await api.post(
                url + "/choice-sync", json=dict(action("choice"), revision=5),
                headers={SOURCE: story_source_digest(loop.current_event)},
            )
            assert result.status_code == 200
            loop._daily_postprocessor.shutdown(wait=True)
            loop = reload_session().game_loop
            shown = await api.post(url + "/event-sync", json={})
            assert shown.status_code == 200 and shown.json()["event_description"] == PROSE
            loop._daily_postprocessor.shutdown(wait=True)
            state = loop.player_state
            original = shown.json()
            assert state.timeline["day_index"] == day + 1
            marker = pending_weekly_scene(state.to_dict())
            assert marker is not None and marker.day_index == day
            raw = dict(state.current_event_data, options=[])
            if damage == "mismatch":
                # A neighboring checkpoint with a different body is not proof.
                raw["event_description"] += "城门在身后合拢。"
            elif damage == "missing":
                del raw["options"]
            state.current_event_data = raw
            assert get_game_db().save_game_progress(game, state)
            reload_session()
            before, count = snapshots(game), len(requests)
            replay = await api.get(url + "/event") if stream else await api.post(url + "/event-sync", json={})
            assert len(requests) == count
            after = snapshots(game)
            if damage == "empty":
                assert replay.status_code == 200
                if stream:
                    assert "event: complete" in replay.text
                else:
                    assert replay.json() == original
                assert after[-1]["current_event_data"] == original
                assert len(after) == len(before) + 1
            else:
                assert replay.status_code in (409, 422, 502, 503) or (stream and "event: error" in replay.text)
                assert "event: complete" not in replay.text and after == before
            assert after[-1]["day_history"] == before[-1]["day_history"]
            assert pending_weekly_scene(after[-1]) == marker
            assert session_store.get(game, user).game_loop.player_state.timeline["day_index"] == day + 1


@pytest.mark.parametrize("provider", [_answer], indirect=True)
@pytest.mark.parametrize("change", [
    "original", "two", "changed", "corrupt", "different", "missing", "duplicate", "wrong_body",
])
@pytest.mark.parametrize("stream", [False, True])
async def test_saved_migration_keeps_its_publication_rules(provider, change, stream):
    requests, _, _ = provider
    with projected_menu(1, saved=True) as (game, user, loop, old, reload_session):
        state = loop.player_state
        menu = state.current_event_data
        if change == "corrupt":
            state.scene_versions["pending_weekly"] = "invalid"
        elif change == "different":
            state.scene_versions["pending_weekly"] = "0:0:" + "a" * 64
        elif change == "missing":
            state.scene_versions.pop("pending_weekly")
        elif change == "wrong_body":
            state.scene_versions["pending_weekly"] = "0:1:" + "b" * 64
        elif change == "two":
            menu["options"] = menu["options"][:2]
        elif change == "duplicate":
            menu["options"][1] = dict(menu["options"][0])
        # A matching previous row alone cannot relax the daily menu rules.
        assert get_game_db().save_game_progress(game, state)
        published = snapshots(game)[-1]
        state.current_event_data = dict(menu, options=[])
        if change == "changed":
            state.current_event_data["event_description"] += "夜色沉沉。"
        assert get_game_db().save_game_progress(game, state)
        reload_session()
        before, count = snapshots(game), len(requests)
        url = f"/api/games/{game}"
        async with client(user) as api:
            replay = await api.get(url + "/event") if stream else await api.post(url + "/event-sync", json={})
        after = snapshots(game)
        assert len(requests) == count
        if change in ("original", "two"):
            assert replay.status_code == 200
            if stream:
                assert "event: complete" in replay.text
            else:
                assert replay.json() == published["current_event_data"]
            assert after[-1] == published and len(after) == len(before) + 1
        else:
            assert replay.status_code in (409, 422, 502, 503) or (stream and "event: error" in replay.text)
            assert "event: complete" not in replay.text and after == before


@pytest.mark.parametrize("provider", [_answer], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("value", [
    "settled", "direct", "reload", "true", "number", "text", "other", "zero_before", "zero_after",
])
async def test_cold_recovery_compares_only_the_false_default_as_absent(
    provider, stream, value,
):
    requests, _, _ = provider
    from src.ai.models import GameEvent
    from src.game.daily_timeline import build_daily_timeline
    from tests.story_commit_fixture import OPTIONS
    from tests.test_daily_prefetch_commit import _claim, _ready

    with projected_menu(1, saved=True) as (game, user, loop, _, reload_session):
        url = f"/api/games/{game}"
        set_feature("daily_recommended_prefetch", True)
        next_day = build_daily_timeline(start_date=loop.player_state.timeline["start_date"], day_index=3)
        original = GameEvent(
            event_id="next", revision=1, story_date=next_day["current_date"], event_description=PROSE,
            options=[dict(option, transition_text=option["text"]) for option in OPTIONS],
        ).model_dump(mode="json")
        task, token = _claim(loop, user)
        assert _ready(task, token, original)
        async with client(user) as api:
            result = await api.post(
                url + "/choice-sync", json=dict(action("choice"), revision=5),
                headers={SOURCE: story_source_digest(loop.current_event)},
            )
            assert result.status_code == 200
            loop._daily_postprocessor.shutdown(wait=True)
            # The ready event was promoted in the same transaction as the choice.
            set_feature("daily_recommended_prefetch", False)
            state = loop.player_state
            assert state.timeline["game_over"] is False
            assert state.current_event_data == original
            recover = value in ("settled", "direct", "reload")
            if not recover and value != "zero_after":
                if value == "other":
                    state.timeline["weekday"] = 91
                else:
                    state.timeline["game_over"] = {"true": True, "number": 0, "text": "false", "zero_before": 0}[value]
            # A later checkpoint can persist the warm state, including its
            # derived flag, after the summary writer normalized its own copy.
            if value == "direct":
                assert "game_over" not in snapshots(game)[-1]["timeline"]
            else:
                assert get_game_db().save_game_progress(game, state)
            if value == "reload":
                assert snapshots(game)[-1]["timeline"]["game_over"] is False
                state = reload_session().game_loop.player_state
                assert "game_over" not in state.timeline
            elif value == "zero_before":
                state.timeline["game_over"] = False
            elif value == "zero_after":
                state.timeline["game_over"] = 0
            state.current_event_data = dict(state.current_event_data, options=[])
            assert get_game_db().save_game_progress(game, state)
            loaded = reload_session().game_loop
            assert "game_over" not in loaded.player_state.timeline
            before, count = snapshots(game), len(requests)
            replay = await api.get(url + "/event") if stream else await api.post(url + "/event-sync", json={})
            after = snapshots(game)
            assert len(requests) == count
            if recover:
                assert replay.status_code == 200
                if stream:
                    assert "event: complete" in replay.text
                else:
                    assert replay.json() == original
                assert after[-1]["current_event_data"] == original and len(after) == len(before) + 1
            else:
                assert replay.status_code in (409, 503) or (stream and "event: error" in replay.text)
                assert after == before
