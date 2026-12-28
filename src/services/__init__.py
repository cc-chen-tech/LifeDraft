"""Services package - 业务服务层"""

from src.observability.story_logging import protect_story_logs
from src.services.entity_recognition_service import EntityRecognitionService
from src.services.image_storage import ImageStorageService
from src.services.item_extraction_service import ItemExtractionService
from src.services.landmark_extraction_service import LandmarkExtractionService

protect_story_logs(
    __name__,
    legacy="""
        base_extraction item_extraction_service landmark_extraction_service collection_service
        image image_service image_storage image.character_service image.scene_service image.prompt_enhancer
    """,
    reviewed="daily_recommended_prefetch daily_world_projection entity_recognition_service image_storage.cleanup",
)

__all__ = [
    "EntityRecognitionService",
    "ImageStorageService",
    "ItemExtractionService",
    "LandmarkExtractionService",
]
