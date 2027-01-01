"""Revisions keep the accepted chapter's length. Regeneration follows the new setting."""

import pytest

from config.feature_flags import reset_features, set_feature
from src.ai.budgets import measure_narrative_length, resolve_daily_round_budget
from src.ai.e2e_story_provider import _daily_story_zh
from src.ai.models import GameEvent
from src.ai.story_rewriter import RevisionTracker
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.daily_generation_intent import pending_daily_choices
from src.game.round.event_generator import apply_daily_event_metadata
from tests.story_round_transport import round_transport
from tests.test_daily_chapter_length import chapter_api, start  # noqa: F401
from tests.test_daily_choice_payoff import _OPTIONS

pytestmark = pytest.mark.api


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["selection", "polish", "regenerate"])
@pytest.mark.parametrize("before,size", [("listen", 1950), ("listen", 2616), ("listen", None), ("standard", None)])
async def test_chapter_length_survives_edits_after_switch_and_reload(api, before, size, action):
    game_id = (await start(api))["game_id"]
    url = f"{game_id}/settings"
    after = "standard" if before == "listen" else "listen"
    assert (await api.patch(url, json={"daily_chapter_length": before})).is_success
    loop = session_store.get(game_id, 1).game_loop
    state = loop.player_state
    budget = resolve_daily_round_budget(state, "expert", "zh")
    original = _daily_story_zh(budget)
    if size:
        original = "".join(original.split())[:size - 1] + "。"
    selected, replacement = "仍没有急着作出决定", "暂时把主意留在心里"
    assert original.count(selected) == 1
    updated = original.replace(selected, replacement)
    event = GameEvent(
        # Generation must overwrite any value supplied by the text provider.
        published_chapter_length="listen" if before == "standard" else None,
        event_description=original,
        options=[{"text": "去查原件", "effects": {}}, {"text": "找人核对", "effects": {}}],
    )
    apply_daily_event_metadata(event, state)
    if before == "standard":
        assert set(event.model_dump()) == {
            "event_id", "revision", "story_date", "event_description", "options", "delivery_notice",
        }
    # The optional new-character queue is already full.
    state.pending_character_introductions = [
        {"character_data": {"name": name}, "introduction_context": "location_change"}
        for name in ("林一", "林二", "林三")
    ]
    loop.current_event = event
    state.current_event_data = event.model_dump()
    db = get_game_db()
    assert db.save_game_progress(game_id, state)
    assert (await api.patch(url, json={"daily_chapter_length": after})).is_success
    session_store.remove(game_id, 1)
    assert (await api.get(str(game_id))).is_success
    loop = session_store.get(game_id, 1).game_loop
    assert loop.current_event == event
    if size == 1950:
        set_feature("daily_listening_length", False)
    set_feature("model_fallback", False)
    current = resolve_daily_round_budget(loop.player_state, "expert", "zh")
    if action == "regenerate":
        expected = current
        updated = _daily_story_zh(expected, followup=True)
        replies = (updated, '{"issues":[],"should_retry":false}', _OPTIONS)
        route, body = "regenerate", {"language": "zh"}
    else:
        expected = budget
        whole = action == "polish"
        replies = (updated if whole else f"<replacement>{replacement}</replacement>", _OPTIONS)
        route, body = "rewrite", {
            "event_id": event.event_id, "revision": 1, "full_story": original,
            "segment_to_replace": "" if whole else selected, "user_instruction": "润色这一处。",
        }
    with round_transport(*replies) as (generate, _, _, requests, _):
        loop.ai_generator.ai_client.client = generate.__self__.client.require_openai_client()
        if action == "selection" and before == "standard":
            forged = dict(body, full_story=original + "茶" * 2100, published_chapter_length="listen")
            assert (await api.post(f"{game_id}/rewrite", json=forged)).status_code == 409
            assert not requests
        response = await api.post(f"{game_id}/{route}", json=body)
        assert response.status_code == 200, response.text[:150]
        assert response.json()["new_story"] == updated
        assert len(requests) == len(replies)
        assert requests[0]["max_tokens"] == expected.max_output_tokens
        if action == "polish":
            hint = requests[0]["messages"][-1]["content"]
            assert "2800-3200字" not in hint
            assert measure_narrative_length(updated, "zh") == measure_narrative_length(original, "zh")
    saved = db.load_game_state(game_id)["current_event_data"]
    assert saved["revision"] == 2 and saved["event_description"] == updated
    if expected.listening:
        assert saved["published_chapter_length"] == "listen"
    else:
        assert "published_chapter_length" not in saved
    state = loop.player_state.model_copy(deep=True)
    state.current_event_data = dict(saved, options=[])
    assert pending_daily_choices(state).model_dump() == state.current_event_data
    assert resolve_daily_round_budget(state, "expert", "zh") == current


@pytest.mark.parametrize("enabled", [False, True])
def test_only_matching_daily_chapter_can_retain_long_limits(enabled):
    from src.game.daily_timeline import build_daily_timeline

    set_feature("daily_listening_length", enabled)
    try:
        state = {"timeline": build_daily_timeline(start_date="2001-06-08", day_index=2)}

        def limits(text, saved, **fields):
            state["current_event_data"] = {"event_description": saved, **fields}
            tracker = RevisionTracker("expert", "zh", daily=True, original_story=text, state=state)
            return tracker.budget.length.target_max, tracker.budget.max_output_tokens

        long = "茶" * 3000
        short = "茶" * 1300
        assert limits(long, short) == (1400, 4096)
        assert limits(long, "叶" * 3000, published_chapter_length="listen") == (1400, 4096)
        assert limits(short, short) == (1400, 4096)
        assert limits(long, long) == (1400, 4096)
        assert limits(long, long, published_chapter_length="listen") == (3200, 6144)
        state["daily_chapter_length"] = "listen"
        assert limits(short, short) == (1400, 4096)
    finally:
        reset_features()
