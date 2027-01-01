"""Apply ordinary round replay checks to scheduled and speculative daily stories."""

from typing import Any

from config.feature_flags import get_feature
from src.game.daily_timeline import build_daily_timeline, is_daily_timeline, normalize_daily_timeline
from src.game.daily_writing_history import history_with_pending_story


def repeats_daily_story(story: str, state: Any, *, source_story: str = "") -> bool:
    if not get_feature("daily_choice_payoff") or not is_daily_timeline(state):
        return False

    from src.ai.story_generator import StoryGenerator

    def read(key: str) -> Any:
        return state.get(key) if isinstance(state, dict) else getattr(state, key, None)

    timeline = read("timeline")
    history = read("day_history") or []
    if source_story:
        index = normalize_daily_timeline(timeline)["day_index"]
        history = history_with_pending_story(history, state, index, source_story)
        timeline = build_daily_timeline(start_date=timeline["start_date"], day_index=index + 1)

    stories = StoryGenerator._committed_round_stories(
        {
            "timeline": timeline, "day_history": history, "save_branch": read("save_branch"),
            "round_history": read("round_history"), "decision_history": read("decision_history"),
            "story_history": read("story_history"), "_weekly_replay_sources": read("_weekly_replay_sources"),
            "week": read("week"), "current_round": read("current_round"),
        },
        "",
    )
    settings = read("character_settings")
    opening = settings.get("opening_story") if isinstance(settings, dict) else None
    if isinstance(opening, str) and opening.strip():
        stories.append(opening)
    return StoryGenerator._repeats_committed_story(story, stories)
