"""Keep generated candidates private until their source survives the save lock."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field as dataclass_field
from threading import RLock
from typing import Any, Iterator, Optional
from uuid import UUID

from sqlalchemy import LargeBinary, Text
from sqlalchemy.orm import Session

from config.feature_flags import protect_narrative_candidates
from src.ai.models import GameEvent
from src.ai.story_exceptions import GenerationFailureCode, StoryGenerationFailure
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.regeneration_receipts import (
    publish_receipt, release_unstarted_receipt, require_receipt, supersede_receipt,
)
from src.api.session_store import session_store
from src.database.collection_snapshot import _RESTRICTED, decode_collection_state, encoded_collection_images
from src.database.models import Game, GameState, SessionLocal
from src.database.save_point_repository import snapshot_digest
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState, gameplay_snapshot
from src.game.daily_chapter_length import daily_chapter_length
from src.game.daily_enrichment import settled_record_identity
from src.game.daily_generation_intent import is_complete_daily_event, pending_daily_choices
from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline
from src.game.game_loop import GameLoop
from src.game.weekly_choices import valid_published_menu as _valid_published_menu
from src.game.weekly_choices import weekly_slot_blocked, weekly_source
from src.game.state import PlayerState
from src.game.story_edit import StoryEditConflict, require_source_event, story_source_digest
from src.services.membership import QuotaExhausted, publish_chapter

STALE = "故事版本已更新，请重新读取已保存的章节。"


class ChapterLengthChanged(EventGenerationConflict):
    """Only the draft budget changed while its source was still current."""


def _attached(loop: GameLoop, session: Any) -> bool:
    return getattr(session, "game_loop", loop) is loop and not getattr(session, "retired", False)


@contextmanager
def story_commit_owner(loop: GameLoop, session: Any, game_id: int) -> Iterator[None]:
    """Serialize only the final commit with retirement or rebinding of this owner."""
    # The session store takes its registry lock before the owner lock. Do not
    # access the registry or wait for generation while holding the owner lock.
    with getattr(session, "commit_lock", nullcontext()):
        if (
            not _attached(loop, session) or getattr(session, "preview", None) is not None
            or getattr(session, "game_id", game_id) != game_id
        ):
            raise StaleGameState("stale_event_revision")
        yield


def _matches_event(loop: GameLoop) -> bool:
    if loop.player_state is None:
        return False
    event = loop.current_event
    saved = loop.player_state.current_event_data
    if event is None or not is_complete_daily_event(event):
        return not is_complete_daily_event(saved)
    if (
        event.story_date
        and is_daily_timeline(loop.player_state)
        and (loop.player_state.timeline or {}).get("current_date") != event.story_date
    ):
        return False
    try:
        require_source_event(event, saved)
        return True
    except StoryEditConflict:
        return False


def _same_chapter(state: PlayerState, other: PlayerState) -> bool:
    if state.save_branch != other.save_branch or is_daily_timeline(state) != is_daily_timeline(other):
        return False
    if is_daily_timeline(state):
        # Settlement adds derived fields (e.g. game_over) which are discarded
        # on reload. Only the canonical start date and day identify the slot.
        if normalize_daily_timeline(state.timeline or {}) != normalize_daily_timeline(
            other.timeline or {}
        ):
            return False
    elif (
        (state.week, state.current_round) != (other.week, other.current_round)
        or state.last_round_full_story != other.last_round_full_story
    ):
        return False
    # A source can be changed in place after menu lookup, even if the row id
    # stays the same. Python equality treats True, 1 and 1.0 as one revision.
    if (
        snapshot_digest({"event": state.current_event_data}) != snapshot_digest({"event": other.current_event_data})
        or state.resume_view != other.resume_view
        or weekly_slot_blocked(state) != weekly_slot_blocked(other)
    ):
        return False
    # Day history is enriched asynchronously. Match the chosen branch without
    # treating newly extracted entities or summaries as a different chapter.
    for left, right in (
        (state.day_history, other.day_history),
        (state.round_history, other.round_history),
    ):
        if len(left) != len(right):
            return False
        for a, b in zip(left, right):
            if not isinstance(a, dict) or not isinstance(b, dict):
                if a != b:
                    return False
                continue
            if settled_record_identity(a) != settled_record_identity(b):
                return False
    return True


def _same_choice_snapshot(left: Any, right: Any) -> bool:
    """Keep the published chapter exact across a cold reload or settings change."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False

    def publication(data: dict[str, Any]) -> dict[str, Any]:
        if not is_daily_timeline(data):
            return data
        # Only the top-level preference affects future chapters. The published
        # length inside current_event_data remains part of the proof.
        data = data.copy()
        data.pop("daily_chapter_length", None)
        timeline = data["timeline"]
        # Settlement writes a literal False which a cold load omits.
        if timeline.get("game_over") is False:
            data["timeline"] = {k: v for k, v in timeline.items() if k != "game_over"}
        return data

    return snapshot_digest(publication(left)) == snapshot_digest(publication(right))


def _matches_choice_row(raw: Any, state: PlayerState) -> bool:
    snapshot = state.to_dict()
    if _same_choice_snapshot(raw, snapshot):
        return True
    if isinstance(raw, dict) and state._loaded_weekly_slot is not None:
        from src.game.pending_weekly_scene import pending_weekly_scene

        marker = pending_weekly_scene(snapshot)
        return bool(
            marker and marker.loaded_from(state, raw)
            and _same_choice_snapshot(PlayerState.from_dict(raw).to_dict(), snapshot)
        )
    # A confirmed weekly rewind may carry private image ownership metadata
    # outside PlayerState. Never project away the event or the branch identity.
    return bool(
        state.save_branch and not is_daily_timeline(state) and isinstance(raw, dict)
        and raw.get("save_branch") == state.save_branch
        and raw.get("current_event_data") == state.current_event_data
        and _same_choice_snapshot(PlayerState.from_dict(raw).to_dict(), snapshot)
    )


def _generation_source(data: dict[str, Any]) -> Optional[PlayerState]:
    """A weekly save with a stale event cannot authorize a new model request."""
    state = PlayerState.from_dict(data)
    if (
        state._loaded_weekly_slot is not None
        and isinstance(data.get("current_event_data"), dict)
        and state.current_event_data is None
    ):
        # Migration correctly drops the settled mirror. Until that transition
        # is durable, never mistake the physical record for an empty slot.
        return None
    return state


def _saved_state(
    db: Session, game_id: int, *, require_generation_source: bool = False
) -> PlayerState:
    latest = (
        db.query(GameState.state_json)
        .filter_by(game_id=game_id)
        .order_by(GameState.state_id.desc())
        .first()
    )
    data = latest[0] if latest else db.query(Game.initial_state).filter_by(game_id=game_id).scalar()
    if not isinstance(data, dict):
        raise StaleGameState(STALE)
    # Use the same profile as a normal game load. Otherwise a background
    # worker can clear the restored fields as it persists a summary.
    if latest:
        data = gameplay_snapshot(db, game_id, data)
    # An explicit resume, summary or ending reads the projected history.
    # Only chapter generation needs the physical slot to authorize a write.
    if not require_generation_source:
        return PlayerState.from_dict(data)
    state = _generation_source(data)
    if state is None:
        raise StaleGameState(STALE)
    return state


def require_current_event(
    loop: Any, game_id: int, session: Any, event: Any, *, regeneration_digest: Optional[str] = None
) -> None:
    """A replay cursor alone cannot identify a version, even in the same slot."""
    if not isinstance(loop, GameLoop):
        return
    with loop._daily_mutation_lock:
        if (
            loop.player_state is None
            or not _attached(loop, session)
            or loop.current_event != event
            or weekly_slot_blocked(loop.player_state)
            or not _matches_event(loop)
        ):
            raise EventGenerationConflict(STALE)
        try:
            with SessionLocal() as db:
                saved = _saved_state(db, game_id)
                if not _same_chapter(loop.player_state, saved):
                    raise EventGenerationConflict(STALE)
                if regeneration_digest:
                    require_receipt(db, game_id, session.user_id, regeneration_digest, saved)
                    if session_store.has_pending_preview(game_id, session.user_id):
                        raise EventGenerationConflict(STALE)
        except Exception as exc:
            raise EventGenerationConflict(STALE) from exc
        # A preview can open and be dismissed during either database read.
        if not _attached(loop, session):
            raise EventGenerationConflict(STALE)


_ENTITY_MAPS = {"relationships", "characters", "items", "landmarks"}


def _merge_current_value(field: str, before: Any, draft: Any, current: Any) -> Any:
    """Accept independent entity keys, but never splice two versions of one entity."""
    if current == before or current == draft:
        return draft
    if draft == before:
        return copy.deepcopy(current)
    if field not in _ENTITY_MAPS:
        raise StaleGameState(STALE)

    missing = object()
    result = dict(draft)
    for name in dict.fromkeys((*before, *current)):
        previous = before.get(name, missing)
        update = current.get(name, missing)
        proposed = draft.get(name, missing)
        if update == previous or proposed == update:
            continue
        if proposed != previous:
            raise StaleGameState(STALE)
        if update is missing:
            result.pop(name, None)
        else:
            result[name] = copy.deepcopy(update)
    return result


@dataclass(frozen=True)
class _Publication:
    state_id: int
    state_json: dict[str, Any] = dataclass_field(repr=False)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous snapshot")
    return result


def _matches_rewind(raw: Any, state: PlayerState) -> bool:
    # Only the storage-owned marker may be absent from the live player state.
    if not isinstance(raw, dict) or raw.get(_RESTRICTED) is not True or not state.save_branch:
        return False
    try:
        branch = UUID(state.save_branch)
    except ValueError:
        return False
    return (
        branch.version == 4 and branch.hex == state.save_branch
        and _same_choice_snapshot(raw, {**state.to_dict(), _RESTRICTED: True})
    )


def _inventory_proof(rows: list[Any]) -> Optional[bytes]:
    media = rows[0][2] if rows else None
    if media is None or any(row[2] != media for row in rows):
        return None
    images, unknown = decode_collection_state(media)
    if images is None or unknown:
        return None
    return hashlib.sha256(media.encode() if isinstance(media, str) else media).digest()


def _choice_chain(
    db: Session, game_id: int, user: int, *, lock: bool = False, rewind: bool = False,
) -> list[Any]:
    # Only inspect older rows for a saved copy or a confirmed daily rewind. Never
    # deserialize unrelated old JSON through the ORM, even on a damaged save.
    payload = (
        GameState.state_json.cast(LargeBinary) if db.get_bind().dialect.name == "sqlite"
        else GameState.state_json.cast(Text)
    )
    query = (
        db.query(GameState.state_id, payload)
        .join(Game, Game.game_id == GameState.game_id)
        .filter(GameState.game_id == game_id, Game.user_id == user)
        .order_by(GameState.state_id.desc()).limit(4)
    )
    selected = query.add_columns(encoded_collection_images(db)) if rewind else query
    return list((selected.with_for_update() if lock else selected).all())


def _chain_proof(rows: list[Any]) -> tuple[tuple[int, bytes], ...]:
    return tuple(
        (pk, hashlib.sha256(data.encode() if isinstance(data, str) else data).digest())
        for pk, data, *_ in rows
    )


@dataclass
class GenerationSnapshot:
    loop: GameLoop
    game_id: int
    session: Any
    source: PlayerState
    draft: GameLoop
    regeneration_receipt_id: Optional[int] = None
    _copies: tuple[tuple[int, bytes], ...] = dataclass_field(default=(), init=False, repr=False)
    _inventory: Optional[bytes] = dataclass_field(default=None, init=False, repr=False)

    @classmethod
    def start(cls, loop: GameLoop, game_id: int, session: Any = None) -> GenerationSnapshot:
        """Copy only the mutable state. Candidate services must close over the copy."""
        with loop._daily_mutation_lock:
            if (
                loop.player_state is None
                or loop.game_id not in (None, game_id)
                or not _attached(loop, session)
                or not _matches_event(loop)
            ):
                raise EventGenerationConflict(STALE)
            source = loop.player_state.model_copy(deep=True)
            data = get_game_db().load_game_state(game_id)
            saved = _generation_source(data) if data is not None else None
            if saved is None or not _same_chapter(source, saved):
                raise EventGenerationConflict(STALE)
            # A different worker can change the preference without changing the chapter.
            source.daily_chapter_length = saved.daily_chapter_length
            loop.player_state.daily_chapter_length = saved.daily_chapter_length
            draft = copy.copy(loop)
            draft.player_state = source.model_copy(deep=True)
            draft._current_event = copy.deepcopy(loop.current_event)
            draft.event_callback = None
            draft.result_callback = None
            draft._daily_mutation_lock = RLock()
            draft._init_round_services()
            return cls(loop, game_id, session, source, draft)

    def reset_draft(self) -> None:
        """Discard provider side effects without taking ownership of a newer branch."""
        self.draft.player_state = self.source.model_copy(deep=True)
        self.draft.current_event = copy.deepcopy(self.loop.current_event)

    def _choice_sources(self) -> list[Any]:
        self._copies = ()
        self._inventory = None
        with SessionLocal() as db:
            rows = (
                db.query(GameState.state_id, GameState.state_json)
                .join(Game, Game.game_id == GameState.game_id)
                .filter(GameState.game_id == self.game_id, Game.user_id == self.session.user_id)
                .order_by(GameState.state_id.desc()).limit(2).all()
            )
            if not rows:
                raise EventGenerationConflict(STALE)
            rewind = not _matches_choice_row(rows[0].state_json, self.source)
            if rewind and not (
                len(rows) == 2 and protect_narrative_candidates(self.game_id)
                and pending_daily_choices(self.source) is not None
                and _matches_rewind(rows[0].state_json, self.source)
            ):
                raise EventGenerationConflict(STALE)
            if rewind or (len(rows) == 2 and _same_choice_snapshot(rows[0].state_json, rows[1].state_json)):
                extended = self._original_menu(db, rows, rewind=rewind)
                if extended is not None:
                    return [rows[0], extended]
                if rewind:
                    raise EventGenerationConflict(STALE)
        return list(rows)

    def _original_menu(self, db: Session, rows: list[Any], *, rewind: bool) -> Optional[_Publication]:
        chain = _choice_chain(db, self.game_id, self.session.user_id, rewind=rewind)
        if [row[0] for row in chain[:2]] != [row.state_id for row in rows]:
            raise EventGenerationConflict(STALE)
        # Retain the byte proof for every copy. Only the default settlement
        # flag and next chapter preference can change between manual saves.
        for i, (pk, payload, *_) in enumerate(chain[1:], 1):
            if payload == chain[0][1]:
                continue
            try:
                head = json.loads(chain[0][1], object_pairs_hook=_unique_keys)
                previous = json.loads(payload, object_pairs_hook=_unique_keys)
                digest = snapshot_digest(head)
                if not isinstance(previous, dict) or digest != snapshot_digest(rows[0].state_json):
                    break
                if snapshot_digest(previous) != digest and _same_choice_snapshot(previous, head):
                    continue
                if i == 1 and not rewind:
                    break
                raw = previous.get("current_event_data")
                if not isinstance(raw, dict) or not raw.get("options"):
                    break
                empty = dict(previous, current_event_data=dict(raw, options=[]))
                if not _same_choice_snapshot(empty, head):
                    break
            except (TypeError, ValueError, RecursionError):
                break
            if rewind:
                self._inventory = _inventory_proof(chain[:i + 1])
                if self._inventory is None:
                    break
            self._copies = _chain_proof(chain[:i + 1])
            return _Publication(pk, previous)
        return None

    def restore_weekly_choices(self) -> Optional[GameEvent]:
        """Reuse only an exact prior publication. Never consult the text-only cache."""
        partial = weekly_source(self.source)
        state = self.draft.player_state
        invalid = StoryGenerationFailure(
            "Unverified weekly chapter", failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE
        )
        if partial is None or partial != self.draft.current_event or state is None:
            raise invalid
        rows = self._choice_sources()
        previous = rows[1].state_json if len(rows) == 2 else None
        raw = previous.get("current_event_data") if isinstance(previous, dict) else None
        projected = self.source._loaded_weekly_slot is not None
        restore_ids = (rows[0].state_id, None)
        event = None
        if (
            isinstance(previous, dict) and isinstance(raw, dict) and raw.get("options") != []
            and _same_choice_snapshot(
                dict(previous, current_event_data=dict(raw, options=[])), rows[0].state_json,
            )
        ):
            try:
                event = GameEvent.model_validate(raw, strict=True)
            except ValueError:
                pass
            if (
                event is None or event.model_dump(exclude_unset=True) != raw
                or not _valid_published_menu(event, self.draft.language)
            ):
                if not projected and not self._copies:
                    raise invalid
                event = None
        if event is not None and isinstance(raw, dict):
            if projected:
                if (raw.get("event_id"), raw.get("revision")) != (partial.event_id, partial.revision):
                    return None
                event.story_date = partial.story_date
                raw = dict(raw, story_date=event.story_date)
            self.draft.current_event = event
            state.current_event_data = raw
            restore_ids = (rows[0].state_id, rows[1].state_id)
        else:
            if projected:
                return None
            generated = self.draft.generate_round_event()
            if generated is None or generated.event_description != partial.event_description:
                raise invalid
            event = generated
        if not self.save(state, restore_ids=restore_ids):
            raise StoryGenerationFailure(
                "Choices could not be restored", failure_code=GenerationFailureCode.PERSISTENCE_FAILED
            )
        return event

    def restore_daily_choices(self) -> GameEvent:
        """Restore the exact published set, never guess from a text-only cache."""
        partial = pending_daily_choices(self.source)
        if partial is None or partial != self.draft.current_event or self.draft.player_state is None:
            raise EventGenerationConflict(STALE)
        rows = self._choice_sources()
        previous = rows[1].state_json if len(rows) == 2 else None
        raw = previous.get("current_event_data") if isinstance(previous, dict) else None
        try:
            event = GameEvent.model_validate(raw, strict=True)
        except ValueError:
            event = None
        if (
            not isinstance(previous, dict) or not isinstance(raw, dict)
            or event is None or event.model_dump() != raw
            or not _valid_published_menu(event, self.draft.language, calendar=self.source)
            or not _same_choice_snapshot(
                dict(previous, current_event_data=dict(raw, options=[])), rows[0].state_json,
            )
            or any(
                not isinstance(day, dict) or type(day.get("day_index")) is not int
                or day["day_index"] >= (self.source.timeline or {})["day_index"]
                or day.get("event_id") == partial.event_id or day.get("story_date") == partial.story_date
                for day in self.source.day_history
            )
            or any(
                isinstance(choice, dict) and choice.get("event_id") == partial.event_id
                for choice in self.source.decision_history
            )
        ):
            if self._inventory is not None:
                raise EventGenerationConflict(STALE)
            # No marker or replacement was written. Explicit regeneration remains separate.
            raise StoryGenerationFailure(
                "Unverified daily choices", failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE
            )
        self.draft.current_event = event
        self.draft.player_state.current_event_data = event.model_dump()
        if not self.save(self.draft.player_state, restore_ids=(rows[0].state_id, rows[1].state_id)):
            raise StoryGenerationFailure(
                "Choices could not be restored", failure_code=GenerationFailureCode.PERSISTENCE_FAILED
            )
        return event

    def save(self, candidate: PlayerState, *, restore_ids: Optional[tuple[int, Optional[int]]] = None) -> bool:
        """Recheck the branch under the database lock, never during provider I/O."""
        live = self.loop.player_state

        def guard(db: Session) -> bool:
            latest = _saved_state(db, self.game_id, require_generation_source=True)
            if (
                live is None
                or live is not self.loop.player_state
                or not _attached(self.loop, self.session)
                or not _matches_event(self.loop)
                or not _same_chapter(self.source, live)
                or not _same_chapter(self.source, latest)
            ):
                return False
            publishes_chapter = (
                restore_ids is None
                and candidate.resume_view is None
                and candidate.current_event_data != self.source.current_event_data
                and is_complete_daily_event(candidate.current_event_data)
            )
            # A different worker can change the next chapter's budget during inference.
            # Published prose and its original choices retain their own length.
            if publishes_chapter and is_daily_timeline(self.source):
                length = daily_chapter_length(latest, self.draft.language) or "standard"
                if self.source.daily_chapter_length != length:
                    raise StaleGameState("daily_chapter_length_changed")
            if restore_ids is not None:
                if (
                    weekly_slot_blocked(candidate) or weekly_slot_blocked(latest, checking_publication=True)
                    or self.loop.current_event != (pending_daily_choices(live) or weekly_source(live))
                    or not _same_choice_snapshot(self.source.to_dict(), live.to_dict())
                ):
                    return False
                if restore_ids[1] is not None:
                    if self._copies:
                        chain = _choice_chain(
                            db, self.game_id, self.session.user_id, lock=True, rewind=self._inventory is not None,
                        )[:len(self._copies)]
                        if _chain_proof(chain) != self._copies:
                            return False
                        if self._inventory is not None and _inventory_proof(chain) != self._inventory:
                            return False
                    # The prior save point can disappear without moving the head.
                    published = (
                        db.query(GameState.state_json)
                        .filter_by(game_id=self.game_id, state_id=restore_ids[1])
                        .with_for_update().scalar()
                    )
                    if self._inventory is not None:
                        if not _matches_rewind(published, candidate):
                            return False
                    elif not _matches_choice_row(published, candidate):
                        return False
            # Generation can update the cast and storylines. Preserve disjoint
            # worker changes, and fail closed if both sides changed a field.
            for field in type(candidate).model_fields:
                before = getattr(self.source, field)
                value = getattr(candidate, field)
                for owner in (latest, live):
                    value = _merge_current_value(field, before, value, getattr(owner, field))
                setattr(candidate, field, value)
            if publishes_chapter:
                # Prose saved before enrollment may have lost its menu and
                # have no debit. Replacing that event is still a free revision.
                previous = self.source.current_event_data or {}
                event_id = (candidate.current_event_data or {})["event_id"]
                prose = previous.get("event_description")
                same_chapter = (
                    previous.get("event_id") == event_id
                    and isinstance(prose, str) and bool(prose.strip())
                )
                if not same_chapter and not is_complete_daily_event(previous):
                    publish_chapter(db, self.game_id, event_id)
            # Intermediate generating/failed markers are not playable outcomes.
            if self.regeneration_receipt_id and candidate.resume_view is None:
                if not is_complete_daily_event(candidate.current_event_data):
                    return False
                publish_receipt(db, self.game_id, self.regeneration_receipt_id, candidate)
            elif publishes_chapter:
                # Older clients can replace the chapter without claiming an operation ID.
                supersede_receipt(db, self.game_id)
            return True

        with self.loop._daily_mutation_lock:
            try:
                checks: dict[str, Any] = {}
                if restore_ids is not None and self._inventory is not None:
                    checks["preserve_collection_access"] = True
                success = get_game_db().save_game_progress(
                    self.game_id, candidate, snapshot_guard=guard,
                    expected_state_id=restore_ids[0] if restore_ids else None,
                    commit_guard=story_commit_owner(self.loop, self.session, self.game_id), **checks,
                )
            except QuotaExhausted:
                raise
            except StaleGameState as exc:
                if exc.args == ("daily_chapter_length_changed",):
                    raise ChapterLengthChanged(STALE) from exc
                raise EventGenerationConflict(STALE) from exc
            if not success:
                return False
            for field in type(candidate).model_fields:
                setattr(live, field, getattr(candidate, field))
            self.loop.current_event = self.draft.current_event
            self.source = candidate.model_copy(deep=True)
            return True


def private_generation(
    loop: Any, game_id: int, session: Any, *, regeneration_receipt_id: Optional[int] = None,
    source_digest: Optional[str] = None, checking_publication: bool = False,
) -> tuple[Any, Optional[GenerationSnapshot]]:
    """Bound game sessions publish through a detached generation candidate."""
    if not isinstance(loop, GameLoop):
        return loop, None
    if regeneration_receipt_id is not None and not _attached(loop, session):
        # Under the game lock, no provider work has started. Later failures must
        # keep their tombstone so a lost reply cannot trigger a second attempt.
        release_unstarted_receipt(game_id, regeneration_receipt_id)
        raise EventGenerationConflict(STALE)
    transaction = GenerationSnapshot.start(loop, game_id, session)
    if weekly_slot_blocked(transaction.source, checking_publication=checking_publication):
        raise EventGenerationConflict(STALE)
    # Compare with the detached source, never with a live pointer before the
    # snapshot. A replay has already been verified against its committed result.
    if source_digest:
        event = transaction.draft.current_event
        if event is None or story_source_digest(event, transaction.source.save_branch) != source_digest:
            raise EventGenerationConflict(STALE)
    transaction.regeneration_receipt_id = regeneration_receipt_id
    return transaction.draft, transaction
