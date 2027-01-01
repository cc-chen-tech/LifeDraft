"""Integration tests for character-settings patch and narrative style separation."""

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from tests.character_settings_fixture import settings_draft
from tests.story_snapshot_fixture import snapshots

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("story_edit_db")]


client = TestClient(app)


class TestCharacterSettingsPatchStyleBoundary:
    """Character-settings patch exists but does not auto-match narrative style."""

    def test_character_settings_endpoint_persists_without_auto_matching_style(self):
        """PATCH saves character settings; narrative style remains a separate endpoint."""
        existing_state = {
            "player_name": "StyleBoundary",
            "week": 0,
            "age": 25,
            "character_settings": {"era": {"year": 1990, "era_description": "modern"}},
            "narrative_style_id": "chinese_classic_saga",
        }
        game_id, headers = settings_draft(existing_state)
        resp = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={
                "character_settings": {
                    "family": {"family_members": [{"name": "father", "role": "father"}]},
                }
            },
            headers=headers,
        )
        assert resp.status_code == 200
        (saved_state,) = snapshots(game_id)
        assert saved_state["narrative_style_id"] == "chinese_classic_saga"
        assert saved_state["character_settings"]["family"]["family_members"][0]["name"] == "father"
        assert "narrative_style_id" not in saved_state["character_settings"]

    def test_character_settings_endpoint_no_auth_returns_401(self):
        """Unauthenticated requests fail at auth instead of silently no-oping."""
        resp = client.patch(
            "/api/games/1/character-settings",
            json={"character_settings": {"era": {"year": 1990}}},
        )
        assert resp.status_code == 401
