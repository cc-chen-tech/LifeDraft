"""API services module."""

from src.observability.story_logging import protect_story_logs

protect_story_logs(__name__, legacy="session_service")
