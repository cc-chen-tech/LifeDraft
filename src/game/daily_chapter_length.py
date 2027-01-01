"""A per-game reading preference, independent of quality and character settings."""

from typing import Any, Literal, Optional

from config.feature_flags import get_feature
from src.game.daily_timeline import is_daily_timeline

DailyChapterLength = Literal["standard", "listen"]


def daily_chapter_length(
    state: Any, language: object, *, published_story: Optional[str] = None
) -> Optional[DailyChapterLength]:
    if language != "zh" or not is_daily_timeline(state):
        return None
    if published_story is not None:
        # A setting change or rollout rollback only affects new chapters.
        saved = (state.get("current_event_data") if isinstance(state, dict)
                 else getattr(state, "current_event_data", None))
        if isinstance(saved, dict):
            return "listen" if (
                saved.get("event_description") == published_story
                and saved.get("published_chapter_length") == "listen"
            ) else "standard"
    if not get_feature("daily_listening_length"):
        return None
    value = (
        state.get("daily_chapter_length") if isinstance(state, dict)
        else getattr(state, "daily_chapter_length", None)
    )
    return "listen" if value == "listen" else "standard"
