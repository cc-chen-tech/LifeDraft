"""A projection worker renders the prompts in the language of the claimed game."""

from datetime import datetime, timedelta
import json

import pytest
from sqlalchemy.orm import sessionmaker

from config.settings import settings
from src.database.models import Game, GameState
from src.game.world_projection_schema import compute_projection_source_hash
from src.services.daily_world_projection import DailyWorldProjectionService
from src.services.daily_world_projection_repository import (
    DailyWorldProjectionRepository,
    ProjectionIdentity,
)
from tests import story_snapshot_fixture, test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

db_engine = story_snapshot_fixture.db_engine
endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("language", ["en", "zh", "unknown"])
def test_default_projection_uses_the_game_language(db_engine, endpoint: Endpoint, language):
    sessions = sessionmaker(bind=db_engine)
    now = datetime.utcnow() + timedelta(days=1)
    if language == "en":
        story, choices = "Lin sorted orders at the shop.", ["Ask the clerk", "Check the receipt"]
        expected = "Extract derived world changes"
    else:
        story, choices = "林岚在店里整理了订单。", ["找店员询问", "核对票据"]
        expected = "提取派生世界变化"
    day = {"event_id": "order", "revision": 1, "story": story, "options": choices}
    with sessions.begin() as db:
        db.add(Game(game_id=1, language=language, initial_state={}))
        db.flush()
        db.add(GameState(game_id=1, week=1, age=25, state_json={"day_history": [day]}))
        DailyWorldProjectionRepository(db).ensure_projection(
            ProjectionIdentity(game_id=1, event_id="order", revision=1, day_index=0),
            compute_projection_source_hash(story, choices),
        )
    url = str(endpoint.client.require_openai_client().base_url)
    assert url.startswith("http://127.0.0.1:")
    previous = settings.OPENAI_BASE_URL
    previous_key = settings.OPENAI_API_KEY
    try:
        settings.OPENAI_BASE_URL = url
        settings.OPENAI_API_KEY = "loopback-only"
        endpoint.replies.append(
            Reply(text=json.dumps({"story_patch": {}, "option_patches": {"0": {}, "1": {}}}))
        )
        worker = DailyWorldProjectionService(session_factory=sessions, now_fn=lambda: now)
        assert worker.run_once(now) == 1
        assert len(endpoint.requests) == 1
        prompt = endpoint.requests[0]["messages"][-1]["content"]
        assert (
            expected in prompt and story in prompt and all(choice in prompt for choice in choices)
        )
    finally:
        settings.OPENAI_API_KEY = previous_key
        settings.OPENAI_BASE_URL = previous
