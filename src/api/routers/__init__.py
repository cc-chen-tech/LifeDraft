"""API routers package."""

from src.observability.story_logging import protect_story_logs

protect_story_logs(
    __name__,
    legacy="character story collection images gameplay.choices gameplay.summary gameplay.sse_helpers",
    reviewed="gameplay.events games",
)
