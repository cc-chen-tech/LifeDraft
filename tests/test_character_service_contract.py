"""CharacterImageService contract tests.

No mocks. Uses real DB session with stub image client and storage service
to verify request/response contract, error handling, and required fields.
"""

import pytest

from src.database.models import (
    Game,
    Image as ImageModel,
    PortraitCandidateBatch,
    PortraitImageGenerationJob,
    User,
)
from src.services.image import ImageContentError, ImageServiceError
from src.services.image.character_service import CharacterImageService
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService

pytestmark = [pytest.mark.unit]

TEST_DIRECTIONS = (
    "外貌方向一：方脸、浓眉、利落的发型；穿符合身份和时代的简洁日常服装",
    "外貌方向二：清瘦长脸、细眉、柔和的发型；穿符合身份和时代的另一种层次搭配",
    "外貌方向三：圆脸、短眉、蓬松的发型；穿符合身份和时代的不同剪裁服装",
)


# ---------------------------------------------------------------------------
# Stub classes -- hand-rolled fakes, NOT unittest.mock
# ---------------------------------------------------------------------------


class StubImageClient:
    """Stub ImageClient that returns preset data without real API calls."""

    def __init__(self, anchor_data=None, images_data=None):
        self.anchor_data = anchor_data or {
            "hair": "黑色短发",
            "eyes": "棕色",
            "face_shape": "瓜子脸",
            "build": "中等身材",
            "skin_tone": "偏白",
            "distinctive_features": [],
            "anchor_summary_sn": "黑色短发，棕色眼睛，中等身材",
        }
        self.images_data = (
            images_data
            if images_data is not None
            else [(b"\x89PNG\r\n\x1a\nfake_image", "test character prompt")]
        )
        self.primary_url = (
            "https://example.com/primary.png"
            if images_data is not None and len(images_data) > 0
            else None
        )
        self.last_generate_call = None
        self.generate_calls = []
        self.last_anchor_call = None

    def generate_appearance_anchor(self, name, description, era="现代", character_settings=None):
        self.last_anchor_call = {
            "name": name,
            "description": description,
            "era": era,
            "character_settings": character_settings,
        }
        return self.anchor_data

    def generate_character_images(
        self,
        name,
        description,
        era="现代",
        style_hint=None,
        num_images=1,
        size=None,
        reference_image_url=None,
        feedback=None,
        extra_params=None,
        candidate_mode=False,
    ):
        self.last_generate_call = {
            "name": name,
            "description": description,
            "era": era,
            "style_hint": style_hint,
            "num_images": num_images,
            "reference_image_url": reference_image_url,
            "feedback": feedback,
            "extra_params": extra_params,
            "candidate_mode": candidate_mode,
        }
        self.generate_calls.append(self.last_generate_call)
        return self.images_data, self.primary_url


def candidate_batch(db_session):
    user = User(private_id="candidate-service-owner", public_id="CANDSERV")
    db_session.add(user)
    db_session.flush()
    game = Game(user_id=user.user_id, initial_state={})
    db_session.add(game)
    db_session.flush()
    job = PortraitImageGenerationJob(
        game_id=game.game_id, user_id=user.user_id, request_json={"game_id": game.game_id}
    )
    db_session.add(job)
    db_session.flush()
    batch = PortraitCandidateBatch(
        game_id=game.game_id, user_id=user.user_id, job_id=job.job_id,
        origin_revision=4, mode="initial",
    )
    db_session.add(batch)
    db_session.commit()
    return game.game_id, batch.batch_id


class TestGenerateCharacterCandidate:
    @pytest.mark.parametrize("slot_index", [0, 1, 2])
    def test_independent_era_bound_candidate_persists_frozen_revision(self, db_session, slot_index):
        game_id, batch_id = candidate_batch(db_session)
        client, storage = StubImageClient(), StubImageStorage()
        service = CharacterImageService(db_session, image_client=client, storage_service=storage)
        image = service.generate_character_candidate(
            game_id=game_id, name="于谦", description="明代书生，28岁", era="明代",
            character_settings={"era": {"era_name": "明代", "era_description": "明朝古代"}},
            direction=TEST_DIRECTIONS[slot_index], batch_id=batch_id,
            slot_index=slot_index,
        )

        assert len(client.generate_calls) == 1
        call = client.generate_calls[0]
        assert call["num_images"] == 1
        assert call["reference_image_url"] is None
        assert "明代" in call["description"] + str(call["style_hint"])
        assert "现代服饰" in call["style_hint"]
        assert "相同脸型" not in call["style_hint"]
        assert client.last_anchor_call is None
        assert storage.last_save_call["entity_name"] == f"于谦_{slot_index + 1}"
        assert image.image_id == db_session.get(ImageModel, image.image_id).image_id
        assert image.entity_key == "player_main"
        assert image.is_active is False and image.is_primary is False
        assert image.metadata_json == {
            "batch_id": batch_id, "slot_index": slot_index,
            "appearance_direction": TEST_DIRECTIONS[slot_index],
            "origin_revision": 4,
            "characterSettings": {"era": {"era_name": "明代", "era_description": "明朝古代"}},
        }

    def test_three_calls_share_role_facts_but_vary_face_hair_and_clothing(self, db_session):
        game_id, batch_id = candidate_batch(db_session)
        client = StubImageClient()
        service = ImageService(db_session, image_client=client, storage_service=StubImageStorage())
        for slot_index, direction in enumerate(TEST_DIRECTIONS):
            service.generate_character_candidate(
                game_id=game_id, name="于谦", description="明代书生，28岁", era="明代",
                character_settings={"era": {"era_description": "明朝古代"}},
                direction=direction, batch_id=batch_id, slot_index=slot_index,
            )
        assert len(client.generate_calls) == 3
        for call in client.generate_calls:
            assert call["name"] == "于谦"
            assert call["era"] == "明代"
            assert "明代书生，28岁" in call["description"]
            assert call["reference_image_url"] is None
            assert call["num_images"] == 1
        descriptions = [call["description"] for call in client.generate_calls]
        assert len(set(descriptions)) == 3
        assert all(word in descriptions[0] for word in ("方脸", "浓眉", "发型", "服装"))
        assert all(word in descriptions[1] for word in ("长脸", "细眉", "发型", "搭配"))
        assert all(word in descriptions[2] for word in ("圆脸", "短眉", "发型", "服装"))
        assert client.last_anchor_call is None

    def test_modern_candidate_keeps_realism_without_same_face_instruction(self, db_session):
        game_id, batch_id = candidate_batch(db_session)
        client = StubImageClient()
        service = CharacterImageService(db_session, image_client=client, storage_service=StubImageStorage())
        service.generate_character_candidate(
            game_id=game_id, name="小岚", description="现代护士，27岁", era="现代",
            character_settings={"era": {"era_description": "现代城市"}},
            direction=TEST_DIRECTIONS[0], batch_id=batch_id, slot_index=0,
        )
        style = client.last_generate_call["style_hint"]
        assert "禁止赛博朋克" in style
        assert "禁止现代服饰" not in style
        assert "同一个人" not in style
        assert "面部特征必须绝对保持一致" not in style

    def test_historical_candidate_final_provider_prompt_keeps_era_and_distinct_look(self, db_session):
        from src.ai.image_client import ImageClient

        game_id, batch_id = candidate_batch(db_session)
        client = ImageClient(api_key="test-key")
        sent_prompts = []

        def capture_provider_prompt(prompt, size, extra_params=None):
            sent_prompts.append(prompt)
            return b"portrait", prompt, "https://example.com/portrait.png"

        client._generator.generate_image_with_url = capture_provider_prompt
        service = CharacterImageService(db_session, image_client=client, storage_service=StubImageStorage())
        service.generate_character_candidate(
            game_id=game_id, name="于谦", description="明代书生，28岁", era="明代",
            character_settings={"era": {"era_description": "明朝古代"}},
            direction=TEST_DIRECTIONS[0], batch_id=batch_id, slot_index=0,
        )
        assert len(sent_prompts) == 1
        prompt = sent_prompts[0]
        assert "明代" in prompt and "明代书生，28岁" in prompt
        assert "方脸" in prompt and "浓眉" in prompt and "简洁日常服装" in prompt
        assert "现代服饰" in prompt  # historical prohibition is retained
        assert "同一个人" not in prompt
        assert "相同的脸型" not in prompt
        assert "保持人物的外貌特征不变" not in prompt
        assert "2024" not in prompt
        assert "棉质衬衫、T恤" not in prompt
        assert "街道、公园、室内、办公室、咖啡厅" not in prompt

    def test_candidate_final_provider_prompt_sanitizes_scifi_era_description(self, db_session):
        from src.ai.image_client import ImageClient

        game_id, batch_id = candidate_batch(db_session)
        client = ImageClient(api_key="test-key")
        sent_prompts = []

        def capture_provider_prompt(prompt, size, extra_params=None):
            sent_prompts.append(prompt)
            return b"portrait", prompt, "https://example.com/portrait.png"

        client._generator.generate_image_with_url = capture_provider_prompt
        service = CharacterImageService(db_session, image_client=client, storage_service=StubImageStorage())
        service.generate_character_candidate(
            game_id=game_id, name="小岚", description="现代护士，27岁",
            era="2026年中国，人工智能与全息投影融入日常生活",
            character_settings={"era": {"era_description": "现代城市"}},
            direction=TEST_DIRECTIONS[1], batch_id=batch_id, slot_index=1,
        )
        assert len(sent_prompts) == 1
        prompt = sent_prompts[0]
        era_section = prompt[prompt.index("【时代背景】"):prompt.index("【外貌特征】")]
        assert "2026" in era_section
        assert "人工智能" not in era_section
        assert "全息投影" not in era_section
        assert "清瘦长脸" in prompt
        assert "同一个人" not in prompt


class FailingImageClient(StubImageClient):
    """ImageClient stub that raises on generate."""

    def generate_character_images(self, **kwargs):
        from src.ai.image_exceptions import ImageGenerationError

        raise ImageGenerationError("API unavailable")


class ContentFailingImageClient(StubImageClient):
    """ImageClient stub that raises ContentInspectionError."""

    def generate_character_images(self, **kwargs):
        from src.ai.image_exceptions import ContentInspectionError

        raise ContentInspectionError("Content inspection failed", original_prompt="bad prompt")


class StubImageStorage:
    """Stub ImageStorageService that returns preset paths."""

    def __init__(self, save_path="local/test/path.png", save_type="local"):
        self.save_path = save_path
        self.save_type = save_type
        self.last_save_call = None
        self.deleted_paths: list = []
        self.get_image_data_returns = b"\x89PNG\r\n\x1a\nstored_data"

    def save_image(self, image_data, game_id, image_type, entity_name):
        self.last_save_call = {
            "image_data": image_data,
            "game_id": game_id,
            "image_type": image_type,
            "entity_name": entity_name,
        }
        return (self.save_path, self.save_type)

    def delete_image(self, storage_path, storage_type=None):
        self.deleted_paths.append(storage_path)
        return True

    def get_image_data(self, storage_path, storage_type=None):
        return self.get_image_data_returns

    def get_image_url(self, storage_path, storage_type=None):
        return f"https://example.com/{storage_path}"


# ============================================================
# CharacterImageService construction
# ============================================================


class TestCharacterServiceConstruction:
    """Contract tests for CharacterImageService.__init__."""

    def test_construct_with_db_and_stubs(self, db_session):
        client = StubImageClient()
        storage = StubImageStorage()
        service = CharacterImageService(db_session, image_client=client, storage_service=storage)
        assert service.db is db_session
        assert service.image_client is client
        assert service.storage_service is storage

    def test_construct_with_defaults_creates_clients(self, db_session):
        """When no clients provided, defaults are created."""
        service = CharacterImageService(db_session)
        assert service.db is db_session
        # When no image_client passed, a real ImageClient is created
        from src.ai.image_client import ImageClient

        assert isinstance(service.image_client, ImageClient)
        assert isinstance(service.storage_service, ImageStorageService)

    def test_construct_with_custom_storage(self, db_session):
        storage = StubImageStorage()
        service = CharacterImageService(db_session, storage_service=storage)
        assert service.storage_service is storage


# ============================================================
# generate_character_image contract tests
# ============================================================


class TestGenerateCharacterImage:
    """Contract tests for generate_character_image using stubs."""

    def _make_service(self, db_session, client=None, storage=None):
        return CharacterImageService(
            db_session,
            image_client=client or StubImageClient(),
            storage_service=storage or StubImageStorage(),
        )

    def test_returns_list_of_image_models(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="张三",
            description="一个年轻的书生",
            era="现代",
        )
        assert isinstance(result, list)
        assert len(result) > 0
        for model in result:
            assert isinstance(model, ImageModel)

    def test_output_has_required_fields(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="李四",
            description="一个侠客",
            era="现代",
        )
        model = result[0]
        # Required fields that should be set
        assert model.game_id == 1
        assert model.image_type == "character"
        assert model.entity_name == "李四"
        assert model.is_active is True
        assert model.storage_path is not None
        assert model.storage_type is not None

    def test_default_is_primary(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="王五",
            description="一个商人",
        )
        assert result[0].is_primary is True

    def test_entity_key_set_correctly(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="赵六",
            description="一个学者",
            entity_key="custom_key",
        )
        assert result[0].entity_key == "custom_key"

    def test_entity_key_default_from_name(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="孙七",
            description="一个医生",
        )
        assert result[0].entity_key == "character_孙七"

    def test_passes_parameters_to_image_client(self, db_session):
        client = StubImageClient()
        service = self._make_service(db_session, client=client)
        service.generate_character_image(
            game_id=1,
            name="周八",
            description="一个程序员",
            era="古代",
            style_hint="水墨画风格",
            num_images=1,
            feedback="请更年轻一些",
        )
        assert client.last_anchor_call is not None
        assert client.last_anchor_call["name"] == "周八"
        assert client.last_anchor_call["description"] == "一个程序员"
        assert client.last_anchor_call["era"] == "古代"

        assert client.last_generate_call is not None
        assert client.last_generate_call["name"] == "周八"
        assert client.last_generate_call["era"] == "古代"
        assert client.last_generate_call["num_images"] == 1
        assert client.last_generate_call["feedback"] == "请更年轻一些"

    def test_num_images_generates_correct_count(self, db_session):
        client = StubImageClient(
            images_data=[
                (b"img1", "prompt1"),
                (b"img2", "prompt2"),
                (b"img3", "prompt3"),
            ]
        )
        service = self._make_service(db_session, client=client)
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            num_images=3,
        )
        assert len(result) == 3

    def test_first_image_is_primary_without_reference(self, db_session):
        client = StubImageClient(
            images_data=[
                (b"img1", "p1"),
                (b"img2", "p2"),
            ]
        )
        service = self._make_service(db_session, client=client)
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            num_images=2,
        )
        assert result[0].is_primary is True
        assert result[1].is_primary is False

    def test_reference_image_sets_is_primary_false(self, db_session):
        client = StubImageClient(images_data=[(b"img1", "p1")])
        service = self._make_service(db_session, client=client)
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            reference_image_url="https://example.com/ref.png",
        )
        assert result[0].is_primary is False

    def test_metadata_stored_in_image_model(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            metadata={"test_key": "test_value"},
        )
        assert result[0].metadata_json is not None
        assert "test_key" in result[0].metadata_json

    def test_appearance_anchor_in_metadata(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
        )
        metadata = result[0].metadata_json or {}
        assert "appearance_anchor" in metadata
        assert isinstance(metadata["appearance_anchor"], dict)

    def test_empty_images_raises_service_error(self, db_session):
        client = StubImageClient(images_data=[])
        service = self._make_service(db_session, client=client)
        with pytest.raises(ImageServiceError, match="没有成功生成任何图片"):
            service.generate_character_image(game_id=1, name="Test", description="test")

    def test_image_generation_error_raises_service_error(self, db_session):
        client = FailingImageClient()
        service = self._make_service(db_session, client=client)
        with pytest.raises(ImageServiceError, match="图像生成失败"):
            service.generate_character_image(game_id=1, name="Test", description="test")

    def test_content_inspection_error_raises_content_error(self, db_session):
        client = ContentFailingImageClient()
        service = self._make_service(db_session, client=client)
        with pytest.raises(ImageContentError):
            service.generate_character_image(game_id=1, name="Test", description="test")

    def test_images_persisted_in_db(self, db_session):
        service = self._make_service(db_session)
        result = service.generate_character_image(
            game_id=1,
            name="db_test",
            description="test",
        )
        # Query back from DB
        saved = (
            db_session.query(ImageModel).filter(ImageModel.image_id == result[0].image_id).first()
        )
        assert saved is not None
        assert saved.entity_name == "db_test"

    def test_old_images_deactivated(self, db_session):
        """When keep_old_active=False, previous active images should be deactivated."""
        service = self._make_service(db_session)
        # Generate first image
        first_result = service.generate_character_image(
            game_id=1,
            name="deactivate_test",
            description="test",
            entity_key="deactivate_key",
        )
        first_id = first_result[0].image_id
        assert first_result[0].is_active is True

        # Generate second image with same entity_key
        second_result = service.generate_character_image(
            game_id=1,
            name="deactivate_test",
            description="test",
            entity_key="deactivate_key",
        )
        # First image should be deactivated
        db_session.refresh(first_result[0])
        assert first_result[0].is_active is False
        assert second_result[0].is_active is True

    def test_keep_old_active_preserves_previous(self, db_session):
        """When keep_old_active=True, old images stay active."""
        service = self._make_service(db_session)
        first_result = service.generate_character_image(
            game_id=1,
            name="keep_test",
            description="test",
            entity_key="keep_key",
        )
        second_result = service.generate_character_image(
            game_id=1,
            name="keep_test",
            description="test",
            entity_key="keep_key",
            keep_old_active=True,
        )
        db_session.refresh(first_result[0])
        assert first_result[0].is_active is True
        assert second_result[0].is_active is True

    def test_storage_save_called(self, db_session):
        storage = StubImageStorage()
        service = self._make_service(db_session, storage=storage)
        service.generate_character_image(game_id=1, name="Test", description="test")
        assert storage.last_save_call is not None
        assert storage.last_save_call["game_id"] == 1
        assert storage.last_save_call["image_type"] == "character"

    def test_modern_era_adds_negative_prompt(self, db_session):
        """现代背景应该加入反科幻 negative_prompt。"""
        client = StubImageClient()
        service = self._make_service(db_session, client=client)
        service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            era="现代",
        )
        extra = client.last_generate_call.get("extra_params")
        assert extra is not None
        assert "negative_prompt" in extra
        assert "赛博朋克" in extra["negative_prompt"]


# ============================================================
# regenerate_image error handling
# ============================================================


class TestRegenerateImageErrorHandling:
    """Contract tests for regenerate_image error flows."""

    def test_invalid_image_id_raises(self, db_session):
        service = CharacterImageService(db_session)
        with pytest.raises(ImageServiceError, match="图片不存在"):
            service.regenerate_image(image_id=99999)


# ============================================================
# regenerate_fresh_image error handling
# ============================================================


class TestRegenerateFreshImageErrorHandling:
    """Contract tests for regenerate_fresh_image error flows."""

    def test_invalid_image_id_raises(self, db_session):
        service = CharacterImageService(db_session)
        with pytest.raises(ImageServiceError, match="图片不存在"):
            service.regenerate_fresh_image(image_id=99999)


# ============================================================
# Exception hierarchy
# ============================================================


class TestImageServiceExceptions:
    """Contract tests for image service exception hierarchy."""

    def test_image_service_error_is_exception(self):
        err = ImageServiceError("test")
        assert isinstance(err, Exception)

    def test_image_service_error_message(self):
        err = ImageServiceError("something failed")
        assert str(err) == "something failed"

    def test_image_content_error_is_image_service_error(self):
        err = ImageContentError("content failed")
        assert isinstance(err, ImageServiceError)

    def test_image_content_error_has_original_prompt(self):
        err = ImageContentError("msg", original_prompt="original prompt text")
        assert err.original_prompt == "original prompt text"

    def test_image_content_error_original_prompt_default(self):
        err = ImageContentError("msg")
        assert err.original_prompt is None

    def test_image_content_error_caught_as_service_error(self):
        with pytest.raises(ImageServiceError):
            raise ImageContentError("test")


# ============================================================
# Edge cases with invalid inputs
# ============================================================


class TestCharacterServiceEdgeCases:
    """Edge case contract tests for CharacterImageService."""

    def test_generate_with_empty_name(self, db_session):
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=StubImageStorage(),
        )
        result = service.generate_character_image(
            game_id=1,
            name="",
            description="test description",
        )
        assert len(result) > 0
        assert result[0].entity_name == ""

    def test_generate_with_empty_description(self, db_session):
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=StubImageStorage(),
        )
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="",
        )
        assert len(result) > 0
        assert result[0].is_active is True

    def test_generate_with_style_hint(self, db_session):
        client = StubImageClient()
        service = CharacterImageService(
            db_session, image_client=client, storage_service=StubImageStorage()
        )
        result = service.generate_character_image(
            game_id=1,
            name="Test",
            description="test",
            style_hint="watercolor painting",
        )
        assert len(result) > 0
        assert client.last_generate_call is not None

    def test_multiple_generations(self, db_session):
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=StubImageStorage(),
        )
        r1 = service.generate_character_image(game_id=1, name="A", description="a")
        r2 = service.generate_character_image(game_id=1, name="B", description="b")
        r3 = service.generate_character_image(game_id=1, name="C", description="c")

        assert r1[0].entity_name == "A"
        assert r2[0].entity_name == "B"
        assert r3[0].entity_name == "C"
        # Each should have unique image IDs
        all_ids = [r1[0].image_id, r2[0].image_id, r3[0].image_id]
        assert len(set(all_ids)) == 3


class TestRegenerateDeletesDeactivatedFiles:
    """P3-存储修复：重生成后，停用的旧图片文件必须被删除。"""

    def test_regenerate_image_deletes_old_files(self, db_session, tmp_path):
        game = Game(initial_state={})
        db_session.add(game)
        db_session.flush()
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=storage,
        )
        first = service.generate_character_image(
            game_id=game.game_id,
            name="del_test",
            description="test",
            entity_key="del_key",
        )
        original = storage.get_full_path(first[0].storage_path)
        assert original.is_file()
        [redrawn] = service.regenerate_image(image_id=first[0].image_id)

        assert not original.exists()
        assert storage.get_full_path(redrawn.storage_path).is_file()

    def test_regenerate_file_deletion_failure_does_not_fail_regeneration(self, db_session, tmp_path, caplog):
        game = Game(initial_state={})
        db_session.add(game)
        db_session.flush()
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=storage,
        )
        first = service.generate_character_image(
            game_id=game.game_id,
            name="del_fail_test",
            description="test",
            entity_key="del_fail_key",
        )
        # Lose the old file *after* it was read, before cleanup runs.
        from sqlalchemy import event

        old_path = storage.get_full_path(first[0].storage_path)

        def remove_old_file(mapper, connection, target):
            old_path.unlink()

        event.listen(ImageModel, "after_insert", remove_old_file, once=True)
        try:
            result = service.regenerate_image(image_id=first[0].image_id)
        finally:
            event.remove(ImageModel, "after_insert", remove_old_file)
        assert "Image not found for deletion" in caplog.text
        assert len(result) == 1
        assert result[0].is_active is True

    def test_failed_fresh_regeneration_keeps_the_existing_image(self, db_session):
        storage = StubImageStorage()
        service = CharacterImageService(
            db_session,
            image_client=StubImageClient(),
            storage_service=storage,
        )
        first = service.generate_character_image(
            game_id=1,
            name="fresh_failure",
            description="test",
            entity_key="fresh_failure_key",
        )
        source_id = first[0].image_id
        service.image_client = FailingImageClient()

        with pytest.raises(ImageServiceError):
            service.regenerate_fresh_image(image_id=source_id, use_deepseek_prompt=False)

        db_session.expire_all()
        assert db_session.get(ImageModel, source_id).is_active is True
        assert storage.deleted_paths == []

    @pytest.mark.parametrize("fresh", [False, True])
    def test_deferred_regeneration_keeps_the_current_portrait(self, db_session, tmp_path, fresh):
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        service = CharacterImageService(
            db_session, image_client=StubImageClient(), storage_service=storage,
        )
        first = service.generate_character_image(
            game_id=1, name="deferred", description="test", entity_key="player_main",
        )
        source_id = first[0].image_id

        if fresh:
            candidates = service.regenerate_fresh_image(
                image_id=source_id, use_deepseek_prompt=False, defer_activation=True,
            )
        else:
            candidates = service.regenerate_image(
                image_id=source_id, defer_activation=True,
            )

        db_session.expire_all()
        assert db_session.get(ImageModel, source_id).is_active is True
        assert db_session.get(ImageModel, candidates[0].image_id).is_active is False
        assert storage.get_full_path(first[0].storage_path).is_file()


@pytest.mark.parametrize("failure", ["error", "empty"])
def test_candidate_feedback_requires_readable_reference(db_session, monkeypatch, failure):
    from src.database.models import PortraitSelection
    game_id, batch_id = candidate_batch(db_session)
    client, storage = StubImageClient(), StubImageStorage()
    service = CharacterImageService(db_session, image_client=client, storage_service=storage)
    image = service.generate_character_candidate(
        game_id=game_id, name="于谦", description="明代书生", era="明代",
        character_settings={"era": {"era_name": "明代"}}, direction=TEST_DIRECTIONS[0],
        batch_id=batch_id, slot_index=0)
    image.is_active = True
    db_session.add(PortraitSelection(game_id=game_id, image_id=image.image_id, is_user_selected=True))
    db_session.commit()

    def read(_):
        if failure == "error":
            raise OSError("storage unavailable")
        return b""
    monkeypatch.setattr(service, "_get_image_data", read)
    with pytest.raises(ImageServiceError, match="参考图片.*重试"):
        service.regenerate_image(image.image_id, feedback="换件衣服", defer_activation=True)
    assert len(client.generate_calls) == 1
    assert client.last_anchor_call is None
    assert db_session.get(ImageModel, image.image_id).is_active
    assert db_session.get(PortraitSelection, game_id).image_id == image.image_id
