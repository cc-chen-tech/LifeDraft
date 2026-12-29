"""Provider-free persistence contracts for scene image reuse and anchors."""

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.database.models import Base, Game
from src.database.models import Image as ImageModel
from src.database.models import SceneImage
from src.services.image.scene_service import SceneImageService
from src.services.image_storage import ImageStorageService
import pytest

pytestmark = [pytest.mark.unit]


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _game(session: Session) -> Game:
    game = Game(language="zh", initial_state={})
    session.add(game)
    session.commit()
    return game


def test_existing_scene_with_local_asset_returns_without_regeneration(tmp_path: Path) -> None:
    session = _session()
    try:
        game = _game(session)
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        storage_path = "scene-cache/round.png"
        target = storage.get_full_path(storage_path)
        target.parent.mkdir(parents=True)
        target.write_bytes(b"scene-cache")
        existing = SceneImage(
            game_id=game.game_id,
            week=2,
            round_number=1,
            stage="event",
            scene_description="已保存的雨夜书院",
            final_prompt="saved prompt",
            storage_path=storage_path,
            storage_type="local",
        )
        session.add(existing)
        session.commit()
        service = SceneImageService(db=session, storage_service=storage)

        reused = service.generate_round_scene_image(
            game_id=int(game.game_id),
            round_number=1,
            story_text="这段文字不应触发生成。",
            character_settings={},
            player_name="林岚",
            week=2,
            stage="event",
        )

        assert reused.scene_id == existing.scene_id
        assert reused.storage_path == storage_path
        assert session.query(SceneImage).count() == 1
    finally:
        session.close()


def test_persisted_appearance_anchor_is_recovered_for_player_manifest() -> None:
    session = _session()
    try:
        game = _game(session)
        image = ImageModel(
            game_id=game.game_id,
            image_type="character",
            entity_name="林岚",
            entity_key="player-lin-lan",
            prompt_text="character anchor",
            storage_path="characters/lin-lan.png",
            storage_type="local",
            metadata_json={
                "appearance_anchor": {
                    "name": "林岚",
                    "face_shape": "鹅蛋脸",
                    "facial_features": "明亮杏眼",
                    "hair_style": "黑色短发",
                    "body_type": "匀称",
                    "version": 1,
                }
            },
        )
        session.add(image)
        session.commit()
        service = SceneImageService(db=session)

        anchor = service._get_appearance_anchor(int(image.image_id))
        manifest = service._build_character_manifest(
            [{"name": "林岚", "description": "29岁，建筑师"}],
            appearance_anchor=anchor,
            player_name="林岚",
        )

        assert anchor is not None
        assert anchor.name == "林岚"
        assert "外貌锚点" in manifest
        assert "鹅蛋脸" in manifest
        assert "黑色短发" in manifest
    finally:
        session.close()


def test_redraw_requires_matching_scene_and_preserves_its_date(tmp_path: Path) -> None:
    from unittest.mock import Mock

    from src.services.image_service import ImageService

    with _session() as session:
        game = _game(session)
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        target = storage.get_full_path(f"{game.game_id}/round_scene/previous.png")
        target.parent.mkdir(parents=True)
        target.write_bytes(b"previous")
        scene = SceneImage(
            game_id=game.game_id, week=1, round_number=9, stage="event",
            story_date="2026-08-22", day_index=9, scene_description="书店门口",
            final_prompt="old", storage_path=f"{game.game_id}/round_scene/previous.png", storage_type="local",
        )
        session.add(scene)
        session.commit()
        client = Mock()
        client.analyze_story_for_illustration.return_value = ("江蓝在书店门口。", "自然光")
        client.edit_image.return_value = [(b"updated", "updated")]
        service = ImageService(session, image_client=client, storage_service=storage)

        def redraw(game_id, index):
            return service.regenerate_round_scene_image(
                game_id=game_id, round_number=index, current_scene_id=scene.scene_id,
                story_text="江蓝在书店门口。", character_settings={}, player_name="江蓝",
                user_prompt="改成清晨",
            )

        for game_id, index in ((game.game_id, 8), (_game(session).game_id, 9)):
            with pytest.raises(ValueError, match="场景插画"):
                redraw(game_id, index)
        client.analyze_story_for_illustration.assert_not_called()
        assert target.read_bytes() == b"previous"

        updated = redraw(game.game_id, 9)
        assert updated.scene_id == scene.scene_id
        assert (updated.week, updated.day_index, updated.stage) == (1, 9, "event")
        assert "2026-08-22" in client.edit_image.call_args.kwargs["prompt"]
        client.analyze_story_for_illustration.assert_not_called()
        assert updated.scene_description == "书店门口"
        assert "改成清晨" in updated.final_prompt
        assert storage.get_image_data(updated.storage_path, "local") == b"updated"
        assert session.query(SceneImage).count() == 1


def test_undated_scene_uses_only_matching_migrated_or_current_day() -> None:
    from src.services.image_service import ImageService

    with _session() as session:
        game = _game(session)
        game.initial_state = {
            "timeline": {"version": 2, "day_index": 11, "current_date": "2026-08-24"},
            "day_history": [
                {"day_index": 9, "legacy_week": 1, "legacy_round": 1, "story_date": "2026-08-22"},
                {"day_index": 10, "story_date": "2026-08-23"},
            ],
        }
        session.commit()
        service = ImageService(session)

        def date_for(week, number):
            return service._scene_date(SceneImage(game_id=game.game_id, week=week, round_number=number))

        assert date_for(1, 1) == "2026-08-22"
        assert date_for(1, 10) == "2026-08-23"
        assert date_for(1, 11) == "2026-08-24"
        assert date_for(1, 9) is None
        assert date_for(0, 1) is None


@pytest.mark.parametrize("with_file", [True, False])
def test_repeated_redraw_does_not_reselect_a_scene_from_the_story_prefix(tmp_path: Path, with_file):
    from unittest.mock import Mock

    from src.services.image_service import ImageService

    with _session() as session:
        game = _game(session)
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        if with_file:
            storage.get_full_path(f"{game.game_id}/round_scene/walk.png").parent.mkdir(parents=True)
            storage.get_full_path(f"{game.game_id}/round_scene/walk.png").write_bytes(b"original")
        excerpt = "从铺子里出来，江蓝沿着石板路往北走。"
        first = "清晨，江蓝站在周志强那间空铺门口。"
        scene = SceneImage(
            game_id=game.game_id, week=0, round_number=2, stage="event",
            story_date="2026-08-15", day_index=2, scene_description=excerpt,
            final_prompt="旧要求", storage_path=f"{game.game_id}/round_scene/walk.png", storage_type="local",
        )
        session.add(scene)
        session.commit()
        scene_id = scene.scene_id
        client = Mock()
        client.analyze_story_for_illustration.return_value = (first, "特写")
        client.edit_image.return_value = [(b"edited", "url")]
        client.generate_image.return_value = (b"restored", "url")
        service = ImageService(session, image_client=client, storage_service=storage)
        for attempt, edit in enumerate(["把白色上衣换成浅蓝短袖", "把光线调暖"]):
            updated = service.regenerate_round_scene_image(
                game_id=game.game_id, round_number=2, current_scene_id=scene_id,
                story_text=first + "谈租约。" * 520 + excerpt,
                character_settings={}, player_name="江蓝", user_prompt=edit,
            )
            session.expire_all()
            saved = session.query(SceneImage).one()
            assert updated.scene_id == saved.scene_id == scene_id
            assert saved.scene_description == excerpt
            assert (saved.story_date, saved.day_index, saved.stage) == ("2026-08-15", 2, "event")
            call = client.edit_image if with_file or attempt else client.generate_image
            kwargs = call.call_args.kwargs
            assert kwargs["extra_params"]["prompt_optimizer"] is False
            assert kwargs["prompt"] == saved.final_prompt
            assert excerpt in saved.final_prompt and first not in saved.final_prompt
            assert edit in saved.final_prompt and "旧要求" not in saved.final_prompt
            assert "2026-08-15" in saved.final_prompt
            if attempt:
                assert "浅蓝短袖" not in saved.final_prompt
        client.analyze_story_for_illustration.assert_not_called()
        assert client.generate_image.call_count == int(not with_file)
        assert client.edit_image.call_count == 1 + int(with_file)


@pytest.mark.parametrize("outcome", ["superseded", "commit_failed", "commit_ack_lost"])
def test_redraw_removes_only_unpublished_files(tmp_path: Path, monkeypatch, outcome):
    from unittest.mock import Mock

    from src.services.image_service import ImageService, ImageServiceError, SceneRedrawConflict

    with _session() as session:
        game = _game(session)
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        original = storage.get_full_path(f"{game.game_id}/round_scene/original.png")
        original.parent.mkdir(parents=True)
        original.write_bytes(b"original")
        scene = SceneImage(
            game_id=game.game_id, week=0, round_number=2, stage="event",
            story_date="2026-08-15", day_index=2, scene_description="江蓝在老街。",
            final_prompt="旧要求", storage_path=f"{game.game_id}/round_scene/original.png", storage_type="local",
        )
        session.add(scene)
        session.commit()
        request = dict(
            game_id=game.game_id, round_number=2, current_scene_id=scene.scene_id,
            story_text=scene.scene_description, character_settings={}, player_name="江蓝",
        )
        client = Mock()
        client.edit_image.return_value = [(b"late", "url")]
        if outcome == "superseded":
            def finish_competing_redraw(**kwargs):
                # Complete a second request while the first is still rendering.
                with Session(session.get_bind()) as other:
                    winner = Mock()
                    winner.edit_image.return_value = [(b"winner", "url")]
                    competing = ImageService(other, image_client=winner, storage_service=storage)
                    competing.regenerate_round_scene_image(**request, user_prompt="换成红色")
                return [(b"late", "url")]

            client.edit_image.side_effect = finish_competing_redraw
            expected_error = "已变更"
        else:
            commit = session.commit

            def fail_commit():
                if outcome == "commit_ack_lost":
                    commit()
                raise RuntimeError("commit failed")

            monkeypatch.setattr(session, "commit", fail_commit)
            expected_error = "commit failed"

        service = ImageService(session, image_client=client, storage_service=storage)
        failure = SceneRedrawConflict if outcome == "superseded" else ImageServiceError
        with pytest.raises(failure, match=expected_error):
            service.regenerate_round_scene_image(**request, user_prompt="换成蓝色")

        session.expire_all()
        saved = session.query(SceneImage).one()
        expected_data, expected_prompt = {
            "superseded": (b"winner", "换成红色"),
            "commit_failed": (b"original", "旧要求"),
            "commit_ack_lost": (b"late", "换成蓝色"),
        }[outcome]
        assert expected_prompt in saved.final_prompt
        assert storage.get_image_data(saved.storage_path, "local") == expected_data
        if outcome != "commit_ack_lost":
            remaining = [p for p in tmp_path.rglob("*") if p.is_file()]
            assert remaining == [storage.get_full_path(saved.storage_path)]
