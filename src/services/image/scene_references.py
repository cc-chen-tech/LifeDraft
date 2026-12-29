"""Select and label same-save pictures for one illustrated passage."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional, Union

from PIL import Image as Bitmap
from PIL import ImageOps
from sqlalchemy import LargeBinary, and_, cast, or_, select
from sqlalchemy.orm import Session

from src.ai.h3_image import H3_MODELS
from src.database.collection_snapshot import CardVisibility
from src.services.image.collection_keys import card_identity, card_query, image_role, ready_candidate_ids, visible_card_images
from src.services.image.reference_source import read_reference
from src.ai.image_client import ImageClient
from src.ai.image_exceptions import ImageGenerationError, ImageProviderError
from src.ai.illustration_review import CORRECTIONS, rejection_message, review
from src.database.models import Image, PortraitSelection, SceneImage
from src.services.image.scene_source import saved_scene_state, scene_history, scene_source
from src.services.image_storage import ImageStorageError, ImageStorageService
from src.services.portrait_selection import scene_reference_scope, scene_portrait

logger = logging.getLogger(__name__)

# Keep the reference set small enough for both generation and visual review.
_LIMITS = {"character": 4, "location": 2, "item": 1}
_LABELS = {"character": "人物", "location": "地点", "item": "物件"}


def queued_images(
    db: Session, game_id: int, *, active_only: bool, include_paths: bool = False,
) -> list[dict[str, Any]]:
    """Collect queue descriptors without loading unrelated JSON, dates or prompts."""
    fields = ["entity_name", "image_type", "entity_key"]
    if include_paths:
        fields.extend(("storage_path", "storage_type"))
    columns = [getattr(Image, field) for field in fields]
    if db.get_bind().dialect.name == "sqlite":
        # SQLite can store invalid UTF-8 in TEXT. Decode per descriptor so a
        # broken row cannot abort the whole query before we see the others.
        columns = [cast(col, LargeBinary).label(field) for col, field in zip(columns, fields)]
    query = db.query(Image.image_id, *columns).filter(Image.game_id == game_id)
    if active_only:
        query = query.filter(Image.is_active.is_(True))
    images = []
    for row in query:
        try:
            images.append({
                field: value.decode("utf-8") if isinstance(value, bytes) else value
                for field, value in row._mapping.items()
            })
        except UnicodeDecodeError:
            continue
    return images


def portrait_ids(game_id: int) -> Any:
    """Never read the selection as a prop, even if its batch slot has expired."""
    selected = select(PortraitSelection.image_id).where(
        PortraitSelection.game_id == game_id, PortraitSelection.image_id.isnot(None),
    )
    return ready_candidate_ids(game_id).union(selected)


def reference_allowed(image: Image, scope: Optional[CardVisibility], gallery_location: bool) -> bool:
    """Collection cards require branch evidence. Standalone locations have a separate owner."""
    kind = str(image.image_type)
    metadata = image.metadata_json
    if image.entity_key == "player_main" or (isinstance(metadata, dict) and metadata.get("batch_id") is not None):
        return False
    if scope is None or gallery_location:
        return True
    return scope.permits("landmark" if kind == "location" else kind, image)


def uses_h3(client: ImageClient) -> bool:
    models = getattr(client, "image_edit_models", None)
    return isinstance(models, (list, tuple)) and bool(models) and models[0] in H3_MODELS


def _mentioned(name: str, passage: str) -> bool:
    if not name:
        return False
    if name.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", passage, re.I))
    return name in passage


def preview(data: bytes, edge: int = 768) -> bytes:
    """Bound data-URI size and remove metadata before sending saved artwork."""
    with Bitmap.open(io.BytesIO(data)) as source:
        source.thumbnail((edge, edge), Bitmap.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(source).convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=89)
        return buffer.getvalue()


@dataclass(frozen=True)
class Reference:
    label: str
    url: str
    image_id: Optional[int] = None


@dataclass(frozen=True)
class SceneReferences:
    ordered: tuple[Reference, ...] = ()

    @property
    def ids(self) -> list[int]:
        # SceneImage has its own id space. Never expose those ids as portrait ids.
        return [ref.image_id for ref in self.ordered if ref.image_id is not None]

    @property
    def legend(self) -> str:
        return "\n".join(f"图{i} · {ref.label}" for i, ref in enumerate(self.ordered, 1))

    def guide(self, prompt: str) -> str:
        if not self.ordered:
            return prompt
        return (
            f"参考图分工（按输入顺序）\n{self.legend}\n"
            "若有底图，保留原镜头并执行本次修改。肖像分别对应各自人物，不要混脸或复制衣服。"
            "地点图只取环境，前情只延续同一人物和同一地点的细节，勿带入无关人物或旧动作。"
            "以本段时间与剧情为准，只画一个连贯镜头，不要拼贴或显示图号。\n" + prompt
        )


# A new game may have illustrated a place long before it has its own gallery
# entry. Keep the name in front of the place type so two bookshops stay distinct.
_PLACE = re.compile(
    r"(?:咖啡馆|电影院|图书馆|博物馆|火车站|公交站|地铁站|"
    r"办公室|实验室|教学楼|工作室|候车室|书店|书房|学校|教室|客厅|餐厅|厨房|"
    r"宿舍|码头|港口|车站|站台|机场|医院|病房|商场|旅馆|剧院|小区|广场|公园|"
    r"茶馆|酒馆|饭店|院子|老宅|庭院|操场|工厂|厂房|仓库|灯塔|楼)"
)

_PLACE_BOUNDARY = re.compile(
    r"[^\u3400-\u9fff]|在|走进|走出|回到|路过|来到|望向|返回|离开|抵达|进入|赶到|穿过|从|的"
)


def _places(passage: str) -> set[str]:
    names = set()
    for suffix in _PLACE.finditer(passage):
        prefix = _PLACE_BOUNDARY.split(passage[max(0, suffix.start() - 10):suffix.start()])[-1]
        name = prefix + suffix.group()
        if 2 <= len(name) <= 10:
            names.add(name)
    return names


def entity_candidates(db: Session, game_id: int, player_name: str) -> list[Image]:
    """Resolve current entity rows once, in the same priority order for both providers."""
    # One authoritative row per card, including the legacy case where
    # two versions remain active. Never retry an older version just
    # because decoding the visible one failed.
    scope = scene_reference_scope(db, game_id)
    assets = [
        image for kind, name, image in visible_card_images(
            db, game_id, player_name=player_name, scope=scope,
        )
        if kind != "player" and name != player_name
    ]
    # Standalone locations are independent of the collection's landmarks.
    # Numeric location keys predate name-based gallery keys. They are
    # usable before a restore but cannot establish a saved card's origin.
    location = image_role("location")
    if scope is None:
        location = or_(location, and_(
            Image.image_type == "location", Image.entity_key.startswith("location_", autoescape=True),
        ))
    rows = (
        db.query(Image)
        .filter(Image.game_id == game_id, Image.is_active.is_(True), location,
                ~Image.image_id.in_(portrait_ids(game_id)))
        .order_by(Image.is_primary.desc(), Image.version.desc(), Image.image_id.desc())
    )
    for row in card_query(db, rows):
        image = card_identity(db, row)
        if image is None or image.entity_name == player_name:
            continue
        if reference_allowed(image, scope, True):
            assets.append(image)
    return assets


@dataclass(frozen=True)
class Selection:
    game_id: int
    passage: str
    player_name: str
    people: tuple[str, ...]
    slot: Optional[tuple[int, int]]

    def revision(self, db: Session) -> str:
        return _revision(*self.candidates(db))

    def candidates(self, db: Session) -> tuple[list[Image], list[tuple[SceneImage, str]]]:
        assets = [
            row for row in entity_candidates(db, self.game_id, self.player_name)
            if _mentioned(str(row.entity_name), self.passage)
        ]
        anchors = {n for n in self.people if n != self.player_name and _mentioned(n, self.passage)}
        anchors.update(str(row.entity_name) for row in assets)
        anchors.update(_places(self.passage))
        if not self.slot or not anchors:
            return assets, []
        week, number = self.slot
        earlier = (
            db.query(SceneImage)
            .filter(SceneImage.game_id == self.game_id, or_(
                SceneImage.week < week,
                and_(SceneImage.week == week, SceneImage.round_number < number),
            ))
            .order_by(SceneImage.week.desc(), SceneImage.round_number.desc(), SceneImage.scene_id.desc())
            .limit(24).all()
        )
        state = saved_scene_state(db, self.game_id) if earlier else {}
        history = scene_history(state)
        frames = []
        for frame in earlier:
            overlap = sorted(n for n in anchors if _mentioned(n, str(frame.scene_description)))
            if not overlap:
                continue
            source = scene_source(state, int(frame.week), int(frame.round_number), history)
            if source.includes(frame):
                frames.append((frame, "前情 · " + "、".join(overlap)))
        return assets, frames


def _revision(assets: list[Image], frames: list[tuple[SceneImage, str]]) -> str:
    keys = [
        [(x.image_id, x.version, x.image_type, x.entity_name, x.storage_type, x.storage_path) for x in assets],
        [(x.scene_id, x.source_key, x.storage_type, x.storage_path, label) for x, label in frames],
    ]
    return hashlib.sha256(json.dumps(keys).encode()).hexdigest()


@dataclass(frozen=True)
class ReferenceSnapshot:
    """No ORM objects or inline pixels cross the prefetch thread boundary."""
    selection: Selection
    revision: str

    def matches(self, db: Session) -> bool:
        return self.revision == self.selection.revision(db)


def collect(
    db: Session, storage: ImageStorageService, game_id: int, passage: str, player_name: str,
    *, portrait: Optional[tuple[Optional[str], Optional[int]]] = None,
    base: Optional[str] = None, slot: Optional[tuple[int, int]] = None,
    people: tuple[str, ...] = (),
    remember: Optional[Callable[[ReferenceSnapshot], None]] = None,
) -> SceneReferences:
    refs: list[Reference] = []
    if base:
        refs.append(Reference("底图 · 当前镜头", base))

    def load(row: Union[Image, SceneImage], label: str) -> bool:
        try:
            blob = read_reference(db, storage, row)
            encoded = base64.b64encode(preview(blob)).decode("ascii")
        except (OSError, ValueError, ImageStorageError, Bitmap.DecompressionBombError):
            logger.warning("Skipping unavailable illustration reference in game %s", game_id)
            return False
        url = f"data:image/jpeg;base64,{encoded}"
        if any(ref.url == url for ref in refs):
            return False
        refs.append(Reference(label, url, int(row.image_id) if isinstance(row, Image) else None))
        return True

    label = f"主角 · {player_name}"
    if portrait is None:
        selected = scene_portrait(db, game_id)
        if selected is not None:
            load(selected, label)
    elif portrait[0]:
        refs.append(Reference(label, portrait[0], portrait[1]))

    # Lookup by the chosen excerpt, not every name that appeared anywhere that day.
    selection = Selection(game_id, passage, player_name, people, slot)
    rows, frames = selection.candidates(db)
    if remember:
        remember(ReferenceSnapshot(selection, _revision(rows, frames)))
    for kind, limit in _LIMITS.items():
        matched: set[str] = set()
        kinds = ("location", "landmark") if kind == "location" else (kind,)
        candidates = [r for r in rows if r.image_type in kinds]
        for row in sorted(candidates, key=lambda r: passage.lower().find(str(r.entity_name).lower())):
            name = str(row.entity_name)
            if name not in matched and load(row, f"{_LABELS[kind]} · {name}"):
                matched.add(name)
                if len(matched) == limit:
                    break
    count = 0
    for frame, label in frames:
        if load(frame, label):
            count += 1
            if count == 2:
                break
    return SceneReferences(tuple(refs))


def draw(
    client: ImageClient, refs: SceneReferences, prompt: str, params: dict[str, Any],
) -> tuple[bytes, str]:
    """Send the very same order that appears in the prompt and the saved provenance."""
    urls = [r.url for r in refs.ordered]
    original = refs.guide(prompt)
    guided = original
    for attempt in (1, 2):
        if urls:
            result = client.edit_image(
                reference_image=urls, prompt=guided, size="1664*928", num_images=1, extra_params=params,
            )
            if not result:
                raise ImageGenerationError("场景插画未返回图片")
            data = result[0][0]
        else:
            data, _ = client.generate_image(prompt=guided, size="1664*928", extra_params=params)
        try:
            candidate = preview(data, edge=1152)
        except (ValueError, OSError, Bitmap.DecompressionBombError) as error:
            raise ImageProviderError(
                code="image_provider_invalid_response", category="invalid_response",
                retryable=True, public_message="场景图片无法读取，请稍后再试。",
            ) from error
        issues = review(
            client, candidate=candidate, references=urls, prompt=original, attempt=attempt,
            has_portrait=any(r.label.startswith(("主角", "人物", "底图")) for r in refs.ordered),
        )
        if not issues:
            return data, guided
        # Only fixed instructions enter the prompt. Never copy free-form reviewer output.
        guided = "优先纠正：" + "。".join(CORRECTIONS[i] for i in issues) + "。\n" + original
    raise ImageProviderError(
        code="image_quality_rejected", category="invalid_response", retryable=True,
        public_message=rejection_message(issues or ()),
    )
