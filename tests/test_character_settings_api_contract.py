"""API contract tests for PATCH /api/games/{game_id}/character-settings."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.game.state import PlayerState
from tests.character_settings_fixture import settings_draft
from tests.story_snapshot_fixture import snapshots

pytestmark = [pytest.mark.api, pytest.mark.usefixtures("story_edit_db")]


client = TestClient(app)
LEGACY_KEYS = {"wealth", "wealth_ledger", "_active_wealth_transaction_id"}


def _assert_no_legacy_keys(value: object) -> None:
    if isinstance(value, dict):
        assert LEGACY_KEYS.isdisjoint(value)
        for nested in value.values():
            _assert_no_legacy_keys(nested)
    elif isinstance(value, list):
        for nested in value:
            _assert_no_legacy_keys(nested)


class TestCharacterSettingsUpdateAPIContract:
    """PATCH /api/games/{game_id}/character-settings should persist late settings."""

    def test_update_character_settings_requires_auth(self) -> None:
        response = client.patch(
            "/api/games/1/character-settings",
            json={"character_settings": {"family": {"family_background": "test"}}},
        )

        assert response.status_code == 401

    def test_update_character_settings_returns_404_for_wrong_owner(self) -> None:
        existing_state = {"player_name": "阿衡", "week": 0, "age": 20}

        game_id, headers = settings_draft(existing_state, wrong_owner=True)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": {"family": {"family_background": "test"}}},
            headers=headers,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "Game not found or not owned by user"
        assert snapshots(game_id) == []

    def test_update_character_settings_cannot_bypass_story_origin_cas(self) -> None:
        existing_state = {
            "player_name": "阿衡",
            "life_vision": "建立长久事业",
            "age": 20,
            "week": 0,
            "character_settings": {
                "story_origin": {
                    "revision": 1,
                    "start_date": "0960-01-01",
                    "starting_age": 20,
                    "era_description": "北宋初年的州城",
                    "life_stage_description": "初入成年的人生阶段",
                    "world_context": "驿路与坊市连接地方社会",
                },
                "start_date": "0960-01-01",
                "era": {"year": 960},
                "age": {"age": 20, "birth_year": 940},
            },
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={
                "character_settings": {
                    "start_date": "2026-01-01",
                    "age": {"age": 28},
                }
            },
            headers=headers,
        )

        assert response.status_code == 409
        assert response.json()["detail"] == {"code": "story_origin_update_required"}
        assert snapshots(game_id) == []

    def test_update_character_settings_merges_and_saves_state(self) -> None:
        existing_state = {
            "player_name": "陆昊然",
            "life_vision": "成为优秀产品经理",
            "age": 26,
            "week": 0,
            "character_settings": {
                "era": {"era_name": "2020年代中国互联网"},
                "age": {"age": 26, "birth_year": 1998},
                "relationships": {
                    "key_people": [
                        {"name": "陈晓雨", "relationship": "朋友", "affinity": 72}
                    ]
                },
            },
        }

        late_settings = {
            "family": {
                "family_background": "普通城市家庭",
                "family_members": ["父亲", "母亲"],
            },
            "relationships": {
                "relationships_description": "产品团队和老朋友是核心关系",
                "key_people": [
                    {"name": "陈晓雨", "relationship": "朋友", "affinity": 72},
                    {"name": "林一凡", "relationship": "同事", "affinity": 55},
                ],
            },
            "traits": {"personality": ["谨慎", "有责任感"]},
            "wealth": {"initial_wealth": "middle"},
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": late_settings},
            headers=headers,
        )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["message"] == "Character settings updated"

        (saved_state,) = snapshots(game_id)
        assert saved_state["player_name"] == "陆昊然"
        assert saved_state["character_settings"]["era"]["era_name"] == "2020年代中国互联网"
        assert saved_state["character_settings"]["age"]["birth_year"] == 1998
        assert saved_state["character_settings"]["family"]["family_background"] == "普通城市家庭"
        assert len(saved_state["character_settings"]["relationships"]["key_people"]) == 2
        assert "wealth" not in saved_state["character_settings"]

    def test_update_character_settings_drops_legacy_generated_wealth(self) -> None:
        existing_state = {
            "player_name": "苏清岚",
            "life_vision": "做现代上海独立游戏",
            "age": 30,
            "week": 0,
            "current_round": 0,
            "wealth": 10000,
            "character_settings": {
                "era": {"era_name": "2024年上海"},
                "age": {"age": 30, "birth_year": 1994},
            },
        }

        late_settings = {
            "wealth": {
                "wealth": 60000,
                "wealth_description": "大厂积蓄、父母支持和天使预付款共计六万元。",
            }
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": late_settings},
            headers=headers,
        )

        assert response.status_code == 200
        (saved_state,) = snapshots(game_id)
        assert "wealth" not in saved_state["character_settings"]
        assert "wealth" not in saved_state

    def test_update_character_settings_drops_legacy_starting_wealth(self) -> None:
        """Legacy starting_wealth payloads are accepted but retired state is discarded."""
        existing_state = {
            "player_name": "张若虚",
            "life_vision": "成为可靠的产品经理",
            "age": 28,
            "week": 0,
            "current_round": 0,
            "wealth": 10000,
            "character_settings": {
                "era": {"era_name": "2024年上海"},
                "age": {"age": 28, "birth_year": 1996},
            },
        }

        late_settings = {
            "wealth": {
                "wealth_level": "中等",
                "starting_wealth": 50000,
                "currency": "¥",
                "currency_name": "元",
            }
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": late_settings},
            headers=headers,
        )

        assert response.status_code == 200
        (saved_state,) = snapshots(game_id)
        assert "wealth" not in saved_state["character_settings"]
        assert "wealth" not in saved_state

    def test_update_character_settings_drops_legacy_currency_wealth_before_play(
        self,
    ) -> None:
        """Formatted legacy currency payloads are also discarded."""
        existing_state = {
            "player_name": "张若虚",
            "life_vision": "成为可靠的产品经理",
            "age": 28,
            "week": 0,
            "current_round": 0,
            "wealth": 10000,
            "character_settings": {
                "era": {"era_name": "2024年上海"},
                "age": {"age": 28, "birth_year": 1996},
            },
        }

        late_settings = {
            "wealth": {
                "wealth_level": "中等",
                "initial_wealth": "50,000元",
                "currency": "¥",
                "currency_name": "元",
            }
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": late_settings},
            headers=headers,
        )

        assert response.status_code == 200
        (saved_state,) = snapshots(game_id)
        assert "wealth" not in saved_state["character_settings"]
        assert "wealth" not in saved_state

    def test_update_character_settings_keeps_live_response_and_next_save_sanitized(
        self,
    ) -> None:
        """A PATCH must not reintroduce retired keys into the live session."""
        from scripts.model_smoke import _create_owned_fixture
        from src.api.deps import create_token
        from src.api.session_store import session_store
        from src.database.singletons import get_game_db

        owner, game_id = _create_owned_fixture(language="zh")
        state = PlayerState(
            player_name="林岚", life_vision="经营一家社区书店", age=31,
            character_settings={"era": {"era_name": "现代上海"}},
        )
        assert get_game_db().save_game_progress(game_id, state)
        nested_legacy_settings = {
            "family": {
                "description": "家里经营小店",
                "wealth": 50_000,
                "audit": [
                    {
                        "wealth_ledger": {"balance": 50_000},
                        "details": {
                            "_active_wealth_transaction_id": "legacy-tx-1",
                            "note": "保留",
                        },
                    }
                ],
            }
        }

        url = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(owner)}"}
        assert client.get(url, headers=headers).status_code == 200
        loop = session_store.get(game_id, owner).game_loop
        try:
            response = client.patch(
                url + "/character-settings", json={"character_settings": nested_legacy_settings},
                headers=headers,
            )
            assert response.status_code == 200
            live = client.get(url, headers=headers)
            assert live.status_code == 200
            assert client.post(url + "/save", headers=headers).status_code == 200
            family = loop.player_state.character_settings["family"]
            assert family["description"] == "家里经营小店"
            assert family["audit"][0]["details"]["note"] == "保留"
            _assert_no_legacy_keys(loop.player_state.to_dict())
            _assert_no_legacy_keys(live.json()["player_state"])
            written = snapshots(game_id)[1:]
            assert len(written) == 2
            for snapshot in written:
                assert snapshot["character_settings"]["family"] == family
                _assert_no_legacy_keys(snapshot)
        finally:
            session_store.remove(game_id, owner)
            loop.shutdown()

    def test_update_character_settings_can_replace_stale_identity_before_play(self) -> None:
        """已有 gameId 继续创建新角色时，应同步覆盖旧 player_name/life_vision。"""
        existing_state = {
            "player_name": "苏清岚",
            "life_vision": "2024年上海，女性独立游戏制作人",
            "age": 30,
            "week": 0,
            "current_round": 0,
            "wealth": 60000,
            "character_settings": {
                "era": {"era_description": "2024年的上海"},
            },
        }

        late_settings = {
            "era": {"era_description": "2026年的深圳"},
            "age": {"age": 32, "birth_year": 1994},
            "wealth": {"wealth": 80000},
        }

        game_id, headers = settings_draft(existing_state)
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={
                "character_settings": late_settings,
                "player_name": "沈若澜",
                "life_vision": "2026年的深圳，女性AI教育产品创始人",
            },
            headers=headers,
        )

        assert response.status_code == 200
        (saved_state,) = snapshots(game_id)
        assert saved_state["player_name"] == "沈若澜"
        assert saved_state["life_vision"] == "2026年的深圳，女性AI教育产品创始人"
        assert saved_state["character_settings"]["era"]["era_description"] == "2026年的深圳"

    def test_update_character_settings_rejects_empty_payload(self) -> None:
        game_id, headers = settings_draft({"player_name": "阿衡", "week": 0, "age": 20})
        response = client.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": {}},
            headers=headers,
        )

        assert response.status_code == 422
        assert snapshots(game_id) == []


@pytest.mark.parametrize("previous", [None, "", [], "慎言", ["慎言"], {"personality": "慎言"}])
def test_interest_edit_keeps_the_last_personality_in_saved_settings(previous: object) -> None:
    initial = {
        "player_name": "陆昊然", "week": 0, "age": 26,
        "character_settings": {"personality": {"traits": ["好胜"]}},
    }
    game_id, headers = settings_draft(initial)
    endpoint = f"/api/games/{game_id}/character-settings"

    def save(traits: object) -> dict:
        response = client.patch(
            endpoint, headers=headers, json={"character_settings": {"traits": traits}},
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        return snapshots(game_id)[-1]["character_settings"]

    first = save(previous)
    assert first["traits"] == previous
    second = save({"interests": ["围棋"]})
    expected = previous["personality"] if isinstance(previous, dict) else previous
    assert second["traits"] == {"personality": expected, "interests": ["围棋"]}
    assert second["personality"] == first["personality"]
    # Explicit replacement still wins over either shape and preserves the interest.
    last = save({"personality": ["安静"]})
    assert last["traits"] == {"personality": ["安静"], "interests": ["围棋"]}
