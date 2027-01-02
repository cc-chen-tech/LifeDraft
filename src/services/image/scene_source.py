"""Bind a scene to the committed story, including after a day enters history."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.database.models import Game, GameState, SceneImage, StoryArchive
from src.database.state_repository import StateRepository
from src.game.daily_timeline import is_daily_timeline
from src.game.pending_weekly_scene import pending_weekly_scene, weekly_scene_slot
from src.game.story_scene_version import scene_version_key, story_text, weekly_result_key
from src.services.image import ImageServiceError
from src.services.image.ownership import delete_unreferenced_file
from src.services.image_storage import ImageStorageService
from src.services.story_import.archive import ARCHIVE_WEEK, readable_chapters


class SceneVersionConflict(ImageServiceError):
    """The requested story is no longer the saved version for this slot."""

    def __init__(self) -> None:
        super().__init__("故事版本已变更，请刷新后重试")


def saved_scene_state(db: Session, game_id: int, *, lock: bool = False) -> dict[str, Any]:
    # Lock only while publishing. In particular, never hold the game lock across rendering.
    if lock:
        StateRepository._lock_game_for_projection_merge(db, game_id)
    latest = (
        db.query(GameState.state_json)
        .filter(GameState.game_id == game_id)
        .order_by(GameState.state_id.desc())
        .first()
    )
    data = (
        latest[0]
        if latest
        else db.query(Game.initial_state).filter(Game.game_id == game_id).scalar()
    )
    from src.database.weekly_scene_history import recover_weekly_art

    if not isinstance(data, dict):
        return {}
    saved = recover_weekly_art(db, game_id, data)
    if saved.get("prior_narrative"):
        # Chapters remain deferred until a pre-calendar scene is actually requested.
        return {**saved, "_scene_archive": db.get(StoryArchive, game_id)}
    return saved


@dataclass(frozen=True)
class SceneSource:
    key: Optional[str] = None
    allow_legacy: bool = True
    day_index: Optional[int] = None
    story_date: Optional[str] = None
    story_text: str = ""
    weekly: bool = False
    choice: str = ""
    continuation: str = ""

    def key_for(self, stage: str) -> Optional[str]:
        # Replaying another choice changes the outcome but not the preceding event.
        if self.key and stage == "result" and (self.choice or self.continuation):
            return weekly_result_key(self.key, self.choice, self.continuation.strip())
        return self.key

    def text_for(self, stage: str) -> str:
        if stage == "result" and self.continuation:
            return self.story_text + "\n\n" + self.continuation
        return self.story_text

    def for_stage(self, stage: str) -> "SceneSource":
        """The event precedes the choice. Only result art belongs to its outcome."""
        if stage == "event":
            return replace(self, choice="", continuation="")
        return self

    def migrated_from(self, saved: "SceneSource") -> bool:
        # Loading can convert a weekly save before the owner writes the new
        # calendar. Only settled history trims both parts. A pending event
        # preserves its original leading and trailing whitespace.
        if not self.weekly or not self.key or self.day_index is None or saved.day_index is not None:
            return False
        projected = replace(saved, day_index=self.day_index, story_date=self.story_date)
        return self == projected or self == replace(
            projected, story_text=saved.story_text.strip(), continuation=saved.continuation.strip()
        )

    def accepts_text(self, text: str, stage: str, *, redraw: bool = False) -> bool:
        if not self.story_text:
            return not self.weekly and self.day_index is None
        if text == self.text_for(stage):
            return True
        if not self.weekly:
            return False
        if not self.continuation or (stage != "result" and not redraw):
            return text == self.story_text.strip()
        # The live reader and history drawer use different choice separators. Only
        # allow their complete saved forms, including for a fallback event redraw.
        return any(
            text == body + separator + ending
            for body, ending in (
                (self.story_text, self.continuation),
                (self.story_text.strip(), self.continuation.strip()),
            )
            for separator in (
                "",  # The live SSE reader appends the continuation directly.
                "\n\n",
                "\n\n--- 选择后的故事发展 ---\n\n",
                f"\n\n--- 主角选择了：{self.choice} ---\n\n",
                f"\n\n--- Player chose: {self.choice} ---\n\n",
            )
        )

    def matches(self, key: Optional[str], stage: str = "event") -> bool:
        return self.allow_legacy if key is None else key == self.key_for(stage)

    def includes(self, row: SceneImage) -> bool:
        if not self.matches(
            row.source_key if isinstance(row.source_key, str) else None, str(row.stage)
        ):
            return False
        return self.matches_date(row.story_date, row.day_index)

    def matches_date(self, date: Any, index: Any) -> bool:
        if self.day_index is None:
            return True
        return index in (None, self.day_index) and (
            self.story_date is None or date in (None, self.story_date)
        )

    def validate(
        self,
        text: str,
        stage: str,
        date: Optional[str],
        index: Optional[int],
        expected: Optional[str] = None,
    ) -> None:
        if expected is not None and self.key_for(stage) != expected:
            raise SceneVersionConflict()
        if self.day_index is not None:
            if index not in (None, self.day_index) or date not in (None, self.story_date):
                raise SceneVersionConflict()
        if not self.accepts_text(text, stage):
            raise SceneVersionConflict()


def scene_history(state: dict[str, Any]) -> dict[tuple[int, int], dict[str, Any]]:
    """Index once per gallery or event batch, including saves migrated from weekly play."""
    if not is_daily_timeline(state):
        return {
            slot: record
            for record in state.get("round_history") or []
            if isinstance(record, dict)
            and (slot := weekly_scene_slot(record.get("week"), record.get("round"))) is not None
        }
    history = {}
    for day in state.get("day_history") or []:
        if not isinstance(day, dict) or not isinstance(day.get("day_index"), int):
            continue
        index = day["day_index"]
        legacy = weekly_scene_slot(day.get("legacy_week"), day.get("legacy_round"))
        history[legacy or (index // 7, index)] = day
    return history


def _weekly_source(
    record: dict[str, Any],
    version: Optional[str],
    *,
    day_index: Optional[int] = None,
    story_date: Optional[str] = None,
) -> SceneSource:
    # Weekly history never recorded the transient event id. The sidecar
    # identifies edits, and unchanged legacy events keep the same prose key
    # across settlement and conversion to the daily calendar.
    text = (
        story_text(record)
        if day_index is None
        else str(record.get("legacy_event_description") or "")
    )
    continuation = record.get(
        "story_continuation" if day_index is None else "legacy_story_continuation"
    )
    key = version or (
        scene_version_key({"event_description": text.strip()}, None) if text else None
    )
    return SceneSource(
        key,
        version is None,
        day_index,
        story_date,
        text,
        weekly=True,
        choice=str(record.get("choice") or ""),
        continuation=str(continuation or ""),
    )


def scene_source(
    state: dict[str, Any],
    week: int,
    number: int,
    history: Optional[dict[tuple[int, int], dict[str, Any]]] = None,
) -> SceneSource:
    from src.game.weekly_records import weekly_draft_scene_key

    if week == ARCHIVE_WEEK:
        archive = state.get("_scene_archive")
        if isinstance(archive, StoryArchive) and number >= 0:
            chapters = readable_chapters(archive)
            if number < len(chapters):
                record = chapters[number]
                return SceneSource(scene_version_key(record, None), False, story_text=record["event_description"])
        return SceneSource(allow_legacy=False)

    version = (state.get("scene_versions") or {}).get(f"{week}:{number}")
    current = state.get("current_event_data")
    current = current if isinstance(current, dict) else {}
    if not is_daily_timeline(state):
        if history is None:
            history = scene_history(state)
        slot = (week, number)
        active = weekly_scene_slot(state.get("week"), state.get("current_round"))
        if slot == active and story_text(current):
            binding = weekly_draft_scene_key(state, slot)
            if binding:
                return _weekly_source(current, binding)
        if slot in history:
            return _weekly_source(history[slot], version)
        if active is None:
            # A partial legacy snapshot may contain prose but no trustworthy
            # round. Keep old images readable without inventing a slot for it.
            return SceneSource(
                version, version is None, weekly=bool(current or state.get("last_round_full_story"))
            )
        if slot == active and story_text(current):
            return _weekly_source(current, version)
        # A sparse old archive can still be viewed. It cannot borrow prose
        # from the active round to mint a fresh illustration.
        older = slot < active
        return SceneSource(allow_legacy=older and not version, weekly=True)

    # The pending round keeps one physical row even after a choice or an edit.
    # Never accept a second (possibly stale) row occupying its calendar coordinates.
    pending = pending_weekly_scene(state)
    projected = pending is not None and (week, number) == pending.physical
    if pending is not None:
        if projected:
            week, number = pending.public
        elif (week, number) == pending.public:
            return SceneSource(allow_legacy=False, day_index=number)

    timeline = state["timeline"]
    index = timeline.get("day_index")
    if (week, number) == (number // 7, index):
        record, date = current, timeline.get("current_date")
    else:
        if history is None:
            history = scene_history(state)
        day = history.get((week, number))
        if day is None:
            # Older saves may lack a history record. Never infer prose from today's event.
            allow_legacy = (
                not projected and version is None and isinstance(index, int) and number < index
            )
            return SceneSource(allow_legacy=allow_legacy, day_index=number)
        record, date, index = day, day.get("story_date"), day["day_index"]
        if "legacy_event_description" in day:
            return _weekly_source(day, version, day_index=index, story_date=date)

    text = story_text(record)
    key = scene_version_key(record, date) if text else None
    if projected and pending is not None:
        if key == pending.original_key and date == pending.story_date == record.get("story_date"):
            version = weekly_draft_scene_key(
                state, pending.physical, settled_day=None if record is current else record,
            ) or version
            return replace(_weekly_source(record, version), day_index=index, story_date=date)
        return SceneSource(key, False, index, date, text)
    return SceneSource(key, version is None and bool(text), index, date, text)


SceneSourceGuard = Callable[[int, int, SceneSource], SceneSource]


def commit_scene(
    db: Session,
    storage: ImageStorageService,
    scene: SceneImage,
    *,
    missing_path: Optional[str] = None,
    guard: Optional[SceneSourceGuard] = None,
) -> SceneImage:
    """Serialize the short publish step with saves and redraws, never the provider call."""
    game_id, week, number = int(scene.game_id), int(scene.week), int(scene.round_number)
    path, storage_type = str(scene.storage_path), str(scene.storage_type)
    expected, stage = scene.source_key, scene.stage

    def current_source() -> SceneSource:
        state = saved_scene_state(db, game_id, lock=True)
        saved = scene_source(state, week, number)
        latest = guard(week, number, saved) if guard is not None else saved
        if latest.key_for(str(stage)) != expected or not latest.includes(scene):
            raise SceneVersionConflict()
        if latest.day_index is not None and latest.day_index != number:
            pending = pending_weekly_scene(state)
            if saved.day_index is None or (pending and (week, number) == pending.physical):
                # The calendar index belongs to the projected view. Reserving it on
                # the original weekly row collides with other branches of this save.
                setattr(scene, "day_index", None)
        return latest

    def find_scene() -> Optional[SceneImage]:
        return (
            db.query(SceneImage)
            .populate_existing()
            .filter_by(game_id=game_id, week=week, round_number=number, stage=stage)
            .first()
        )

    def discard_unused() -> None:
        # Only new relative scene paths are owned by this publication. Never target
        # an absolute legacy path that might have been supplied by a custom store.
        if storage_type == "local" and not path.startswith(f"{game_id}/round_scene/"):
            return
        delete_unreferenced_file(db, storage, path, storage_type)

    try:
        source = current_source()
        row = find_scene()
        if row is None:
            db.add(scene)
            row = scene
        elif not source.includes(row) or row.storage_path == missing_path:
            # A failed cleanup can leave an obsolete row occupying both unique indexes.
            for name in (
                "source_key",
                "story_date",
                "day_index",
                "scene_description",
                "final_prompt",
                "storage_path",
                "storage_type",
                "referenced_images",
                "importance_score",
            ):
                setattr(row, name, getattr(scene, name))
            setattr(row, "created_at", datetime.utcnow())
        else:
            db.commit()
            if row.storage_path != path:
                discard_unused()
            return row
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            detail = str(exc.orig or exc).lower()
            if "unique" not in detail and "duplicate" not in detail:
                raise ImageServiceError("数据库完整性错误") from exc
            source = current_source()
            winner = find_scene()
            if winner is None or not source.includes(winner):
                raise SceneVersionConflict() from exc
            db.commit()
            if winner.storage_path != path:
                discard_unused()
            return winner
        return row
    except Exception:
        db.rollback()
        # A lost acknowledgement can leave this path live in another transaction.
        discard_unused()
        raise
