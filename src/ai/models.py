"""AI event models."""

import json
import uuid
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, ValidationError, field_validator, model_serializer

from src.game.effects import normalize_gameplay_effects


class EventOption(BaseModel):
    """Represents a single option in an event."""

    text: str = Field(..., max_length=200)  # Increased for longer option text
    effects: Dict[str, Any] = Field(...)
    likely_choice: bool = Field(
        default=False
    )  # Whether this is the character's likely choice
    transition_text: Optional[str] = Field(default=None, max_length=80)

    @field_validator("effects", mode="before")
    @classmethod
    def normalize_effects(cls, value: Any) -> Dict[str, Any]:
        """Keep resources and validated relationship effects; discard other keys."""
        return normalize_gameplay_effects(value)


class StoryDeliveryNotice(BaseModel):
    """Sanitized player-facing explanation for a deliverable degraded story."""

    code: Literal["SOFT_VALIDATION_FALLBACK", "SAFE_FIRST_DAY_FALLBACK"] = (
        "SOFT_VALIDATION_FALLBACK"
    )
    summary: str
    reason: str
    retryable: bool = True
    attempts_used: int = Field(..., ge=1)


class GameEvent(BaseModel):
    """Represents a complete game event."""

    event_id: str = Field(default_factory=lambda: f"evt_{uuid.uuid4().hex}")
    revision: int = Field(default=1, ge=1)
    story_date: str = Field(default="")
    event_description: str = Field(
        ...
    )  # Removed max_length limit to support long stories
    options: List[EventOption] = Field(..., min_length=2, max_length=4)
    delivery_notice: Optional[StoryDeliveryNotice] = None

    # Absence represents an ordinary chapter, including pre-feature saves.
    published_chapter_length: Optional[Literal["listen"]] = None

    @model_serializer(mode="wrap")
    def _serialize_event(self, handler: SerializerFunctionWrapHandler) -> Dict[str, Any]:
        data: Dict[str, Any] = handler(self)
        if self.published_chapter_length is None:
            data.pop("published_chapter_length", None)
        return data

    @classmethod
    def from_json(cls, json_str: str) -> "GameEvent":
        """Create GameEvent from JSON string."""
        try:
            data = json.loads(json_str)
            return cls(**data)
        except (json.JSONDecodeError, ValidationError) as e:
            raise ValueError(f"Invalid event format: {e}")


class RecoverableGameEvent(GameEvent):
    """Persisted in-progress event that may not have options yet."""

    options: List[EventOption] = Field(default_factory=list, max_length=4)
