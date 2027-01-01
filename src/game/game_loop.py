"""Core game loop implementation."""

import logging
from threading import Event, RLock
import random
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import Any, Callable, Dict, NamedTuple, Optional, Union
from uuid import uuid4

from config.feature_flags import get_feature
from config.settings import settings
from config.prompts._helpers import _collect_available_people
from src.ai.daily_scene import pending_consequences
from src.ai.generator import EventGenerator
from src.ai.harness.quality_level import QualityLevel
from src.ai.models import EventOption, GameEvent
from src.ai.story_exceptions import StoryGenerationFailure
from src.ai.summary_quality import usable_summary
from src.game.character_creation import CharacterCreator
from src.game.daily_generation_intent import versioned_daily_story
from src.game.daily_timeline import legacy_position_day_index, weekly_slot
from src.game.weekly_records import weekly_history_blocks
from src.game.decisions import process_decision
from src.game.historical_summary_selector import HistoricalSummarySelector
from src.game.narrative_manager import NarrativeManager
from src.game.parallel_postprocessor import ParallelPostProcessor
from src.game.period_summaries import (
    latest_summary, needs_period_repair, stored_period, store_period, weekly_year_material,
    year_boundary,
)
from src.game.round.system_mixin import RoundSystemMixin
from src.game.state import PlayerState
from src.game.story_service import StoryService
from src.game.world_model_updater import WorldModelUpdater
from src.game.yearly_summary import YearlySummaryGenerator
from src.mcp.relationship_service import RelationshipMCPService

logger = logging.getLogger(__name__)


class _DeclineReceipt(NamedTuple):
    end: int
    attempt: str


class _PeriodWrite(NamedTuple):
    key: str
    cancelled: Event
    result: Union[Dict[str, Any], _DeclineReceipt]

    def current(self, token: Event) -> bool:
        if token is not self.cancelled or self.cancelled.is_set():
            return False
        return isinstance(self.result, dict) or get_feature("four_week_retry_limit")


class GameLoop(RoundSystemMixin):
    """Manages the main game loop.

    Inherits Multi-Round System functionality from RoundSystemMixin.
    """

    def _select_display_summary_context(self) -> tuple[Optional[str], Optional[str]]:
        """Return legacy prose memory only while structured memory is disabled."""
        if get_feature("structured_story_memory"):
            return None, None

        four_week_summary = None
        if self.player_state and self.player_state.four_week_summaries:
            four_week_summary = latest_summary(self.player_state, self.player_state.four_week_summaries)

        yearly_summary = None
        if (
            self.player_state
            and self.player_state.yearly_summaries
            and random.random() < 0.5
        ):
            yearly_summary = latest_summary(self.player_state, self.player_state.yearly_summaries)
            if yearly_summary:
                logger.info("Including yearly summary in event generation context")
        return four_week_summary, yearly_summary

    def __init__(
        self,
        language: str = "en",
        ai_generator: Optional[EventGenerator] = None,
        event_callback: Optional[Callable] = None,
        result_callback: Optional[Callable] = None,
        quality_level=None,
    ):
        """
        Initialize the game loop.

        Args:
            language: Language code ('en' or 'zh')
            ai_generator: Optional EventGenerator instance
            event_callback: Optional callback for when events are generated
            result_callback: Optional callback for when decisions are processed
            quality_level: Story generation quality level (fast/expert/master)
        """
        self.language = language
        self.ai_generator = ai_generator or EventGenerator(quality_level=quality_level)
        self.quality_level = quality_level
        self.event_callback = event_callback
        self.result_callback = result_callback
        self.game_id: Optional[int] = None
        self.player_state: Optional[PlayerState] = None  # type: ignore[assignment]
        self.current_event: Optional[GameEvent] = None
        self._generating: bool = False  # Flag to prevent concurrent generation
        self._generating_start_time: Optional[float] = (
            None  # Track when generation started
        )
        self._GENERATION_TIMEOUT = (
            settings.GENERATION_TIMEOUT
        )  # Max seconds before auto-reset
        self.milestone_weeks = settings.MILESTONE_WEEKS  # Milestone events
        self.yearly_summary_gen = YearlySummaryGenerator(self.ai_generator, language)
        self.relationship_service = RelationshipMCPService()
        self.story_service = StoryService(self.ai_generator, language)
        self.character_creator = CharacterCreator(
            ai_generator=self.ai_generator, language=language
        )
        # Extracted sub-services (Phase 3 God Class decomposition)
        self.narrative_mgr = NarrativeManager()
        self.world_updater = WorldModelUpdater()
        self.summary_selector = HistoricalSummarySelector()
        self.last_year_start_week = 0  # Track year boundaries
        self.last_year_start_state: Optional[dict[str, Any]] = (
            None  # Track state at year start
        )
        self.last_event_week = -1  # Track when last event was generated
        # Parallel post-processor (lazy init, managed by feature flag)
        self._parallel_postprocessor: Optional[ParallelPostProcessor] = None
        self._daily_postprocessor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="daily-postproc"
        )
        # Period reductions may take several calls. Serialize them separately
        # so the next day's world updates never wait behind a year in review.
        self._period_postprocessor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="period-summary"
        )
        self._period_commit_lock = RLock()
        self._period_cancelled = Event()
        self._daily_postprocess_persist_callback: Optional[Callable[[], bool]] = None
        self._pending_period: Optional[_PeriodWrite] = None
        # Choice settlement and current-day replacement share one commit lock so
        # a slow rewrite/regeneration cannot resurrect an already-settled day.
        self._daily_mutation_lock = RLock()
        self._deferred_days: Optional[dict[str, tuple[Any, ...]]] = None

    def set_quality_level(
        self,
        quality_level: Any,
        *,
        ai_generator: Optional[EventGenerator] = None,
    ) -> None:
        """Apply one quality tier to every live service immediately."""
        normalized = QualityLevel(quality_level or QualityLevel.EXPERT).value
        current_event = (
            self.current_event.model_copy(deep=True)
            if self.current_event is not None
            else None
        )
        self.quality_level = normalized
        self.ai_generator = ai_generator or EventGenerator(quality_level=normalized)
        self.yearly_summary_gen = YearlySummaryGenerator(
            self.ai_generator, self.language
        )
        self.character_creator = CharacterCreator(
            ai_generator=self.ai_generator,
            language=self.language,
        )
        self.story_service = StoryService(self.ai_generator, self.language)

        if any(
            hasattr(self, name)
            for name in (
                "_event_generator_service",
                "_choice_processor",
                "_finalizer",
            )
        ):
            self._current_event = current_event
            self._init_round_services()
            self.current_event = current_event

    def start_new_game(
        self, initial_state: Optional[Dict[str, Any]] = None
    ) -> PlayerState:
        """
        Start a new game.

        Args:
            initial_state: Optional initial state dictionary

        Returns:
            Initialized PlayerState
        """
        if initial_state:
            self.player_state = PlayerState.from_dict(initial_state)
        else:
            self.player_state = PlayerState()
            # Relationships will be set from character settings, no default relationships

        # 从character_settings初始化角色系统
        if self.player_state.character_settings:
            self.player_state.initialize_characters_from_settings()
            logger.debug(
                f"Initialized {len(self.player_state.characters)} characters from settings"
            )

        # Initialize weekly event tracking
        # Set to -1 to ensure first event (week 0) can be generated
        self.last_event_week = -1
        # Clear current_event when starting new game
        self.current_event = None
        self.player_state.current_event_data = None

        logger.info(
            f"Started new game at age {self.player_state.age}, 第{self.player_state.week + 1}周"
        )
        return self.player_state

    def load_game(
        self, state_dict: Dict[str, Any], *, resume_workers: bool = True
    ) -> PlayerState:
        """
        Load a game from saved state.

        Args:
            state_dict: Saved state dictionary

        Returns:
            Loaded PlayerState
        """
        self._deferred_days = None
        stored_game_id = state_dict.get("_game_id")
        if (
            isinstance(stored_game_id, int)
            and not isinstance(stored_game_id, bool)
            and stored_game_id > 0
        ):
            self.game_id = stored_game_id
        self.player_state = PlayerState.from_dict(state_dict)
        rewind_state_id = state_dict.get("_loaded_save_point_state_id")
        if (
            get_feature("daily_world_projection_v1")
            and isinstance(rewind_state_id, int)
            and not isinstance(rewind_state_id, bool)
            and rewind_state_id > 0
        ):
            self.player_state.world_projection_state["rewind_from_state_id"] = (
                rewind_state_id
            )

        # 如果characters为空但有character_settings，尝试初始化
        if not self.player_state.characters and self.player_state.character_settings:
            self.player_state.initialize_characters_from_settings()
            logger.debug(
                f"Initialized {len(self.player_state.characters)} characters from settings on load"
            )

        # Restore current_event if it was saved
        logger.info(
            f"[LoadGame] current_event_data exists: {self.player_state.current_event_data is not None}"
        )
        if self.player_state.current_event_data:
            # 检查 round_history 是否已有当前轮次条目
            current_week = self.player_state.week
            current_round = self.player_state.current_round
            round_history = self.player_state.round_history or []

            # A validated later calendar chapter outranks the frozen cursor.
            # Old projections may lack a pending marker even on a settled day.
            later_day = (
                versioned_daily_story(self.player_state) is not None
                and (self.player_state.timeline or {}).get("day_index", 0)
                > legacy_position_day_index(current_week, current_round)
            )
            already_processed = not later_day and any(
                weekly_slot(entry.get("week", 0), entry.get("round", 0)) == (current_week, current_round)
                for entry in round_history
            )

            if already_processed and weekly_history_blocks(
                self.player_state, (current_week, current_round), checking_publication=True,
            ):
                logger.info(
                    f"[LoadGame] current_event_data is stale "
                    f"(round {current_week}-{current_round} already in history), clearing"
                )
                self.player_state.current_event_data = None
                self.current_event = None
            else:
                try:
                    from src.ai.models import GameEvent, RecoverableGameEvent

                    self.current_event = GameEvent(
                        **self.player_state.current_event_data
                    )
                    logger.info(
                        "[LoadGame] Restored current event length=%d",
                        len(self.current_event.event_description),
                    )
                except Exception as e:
                    event_description = self.player_state.current_event_data.get(
                        "event_description", ""
                    )
                    if event_description:
                        saved_options = (
                            self.player_state.current_event_data.get("options") or []
                        )
                        try:
                            from src.game.daily_generation_intent import read_daily_story, saved_daily_story
                            from src.game.weekly_choices import weekly_source

                            self.current_event = (
                                read_daily_story(saved_daily_story(self.player_state))
                                or weekly_source(self.player_state, loaded=state_dict)
                                or RecoverableGameEvent(
                                    event_description=event_description, options=saved_options,
                                )
                            )
                        except Exception as recoverable_error:
                            logger.warning(
                                "[LoadGame] Dropping malformed partial event options error_type=%s",
                                type(recoverable_error).__name__,
                            )
                            self.current_event = RecoverableGameEvent(
                                event_description=event_description,
                                options=[],
                            )
                        logger.info(
                            "[LoadGame] Restored partial current event length=%d",
                            len(event_description),
                        )
                    else:
                        logger.warning(
                            "[LoadGame] Failed to restore current event error_type=%s", type(e).__name__
                        )
                        self.current_event = None
        else:
            logger.info(
                "[LoadGame] No current_event_data, setting current_event to None"
            )
            self.current_event = None

        # Daily settlement is never held hostage by enrichment. Preserve all
        # pending records and surface them to the normal background worker on
        # every restore.
        if resume_workers:
            self.resume_daily_workers(state_dict)

        # Initialize year tracking based on loaded state
        # Older annual archives can end in a plain-text review with no date.
        self.last_year_start_week = max(
            (year_boundary(item) for item in self.player_state.yearly_summaries),
            default=0,
        )

        self.last_year_start_state = self.player_state.to_dict()  # type: ignore[assignment]

        # Initialize weekly event tracking
        # Check if we've already made a decision this week
        current_week = self.player_state.week
        week_decisions = [
            d
            for d in self.player_state.decision_history
            if d.get("week", 0) == current_week
        ]

        if week_decisions:
            # We already had an event this week
            self.last_event_week = current_week
        else:
            # No event yet this week, but check if we have a saved current_event
            if self.current_event:
                # We have a saved event, mark as generated
                self.last_event_week = current_week
            else:
                # No event saved, allow generation
                self.last_event_week = current_week - 1

        # Restore narrative_style_id from saved state
        style_id = state_dict.get("narrative_style_id")
        if style_id:
            self.narrative_style_id = style_id
            logger.info(f"[LoadGame] Restored narrative_style_id={style_id}")

        logger.info(
            f"Loaded game at age {self.player_state.age}, 第{self.player_state.week + 1}周"
        )
        return self.player_state

    def resume_daily_workers(self, state_dict: Dict[str, Any]) -> None:
        """A temporary save-point view must not submit work for an uncommitted branch."""
        if self.player_state is not None and self.player_state.timeline_version == 2:
            self._retry_pending_daily_postprocessing()
            self._reconcile_daily_world_projections(state_dict)

    def _reconcile_daily_world_projections(self, state_dict: Dict[str, Any]) -> None:
        """Restore only explicitly recoverable projection work after a daily load."""

        if not get_feature("daily_world_projection_v1"):
            return
        game_id = state_dict.get("_game_id")
        if not isinstance(game_id, int) or game_id <= 0:
            return
        self._initialize_projection_migration_baseline()
        from src.services.daily_world_projection import (
            enqueue_accepted_daily_world_projection,
        )
        from src.game.daily_generation_intent import is_complete_daily_event

        current_data = self.player_state.current_event_data
        if (
            isinstance(current_data, dict)
            and self._is_complete_persisted_daily_event(
                current_data, is_complete_daily_event
            )
            and self.current_event is not None
        ):
            enqueue_accepted_daily_world_projection(
                game_id, self.current_event, self.player_state, replacement=True
            )
        for record in self.player_state.day_history:
            if not isinstance(record, dict):
                continue
            if record.get(
                "world_projection_status"
            ) != "pending" or not self._is_complete_persisted_daily_event(
                record, is_complete_daily_event
            ):
                continue
            enqueue_accepted_daily_world_projection(game_id, record, self.player_state)

    def _initialize_projection_migration_baseline(self) -> None:
        """Advance across the contiguous legacy prefix that predates projections."""

        from src.game.world_projection_state import (
            initialize_legacy_projection_baseline,
        )

        initialize_legacy_projection_baseline(self.player_state)

    @staticmethod
    def _is_complete_persisted_daily_event(
        value: Dict[str, Any], complete: Any
    ) -> bool:
        """Reject defaults synthesized while recovering an incomplete raw payload."""

        event_id = value.get("event_id")
        revision = value.get("revision")
        return bool(
            isinstance(event_id, str)
            and event_id.strip()
            and isinstance(revision, int)
            and revision >= 1
            and complete(value)
        )

    @staticmethod
    def _pending_daily_work(state: PlayerState) -> dict[str, tuple[Any, ...]]:
        from src.game.daily_enrichment import enrichment_days, settled_record_identity

        return {
            str(record["event_id"]): (
                settled_record_identity(record),
                record.get("postprocessing_status"),
                record.get("postprocessing"),
            )
            for record in enrichment_days(state)
            if isinstance(record, dict) and record.get("event_id")
            and (
                record.get("postprocessing_status") in {"pending", "failed"}
                or (record.get("postprocessing_status") == "complete"
                    and needs_period_repair(state, record))
            )
        }

    def defer_daily_workers(self) -> None:
        """A receipt lookup cannot spend the recovery budget for an earlier day."""
        if self.player_state is not None and self.player_state.timeline_version == 2:
            self._deferred_days = self._pending_daily_work(self.player_state)

    @property
    def has_deferred_workers(self) -> bool:
        return self._deferred_days is not None

    def resume_deferred_daily_workers(self, saved: PlayerState) -> bool:
        """Claim once under the owning session's locks on an explicit game load."""
        prior, self._deferred_days = self._deferred_days, None
        if prior is None or self._period_cancelled.is_set():
            return False
        # Another worker may already have enriched the same chapter. Do not
        # repeat that work or claim a later settlement's independent retry.
        outstanding = self._pending_daily_work(saved)
        if self.player_state is not None and get_feature("four_week_retry_limit"):
            # A second session may have declined another draft since the cold receipt.
            self.player_state.four_week_rejections = deepcopy(saved.four_week_rejections)
        self._retry_pending_daily_postprocessing({
            key: source for key, source in prior.items() if outstanding.get(key) == source
        })
        return True

    def _retry_pending_daily_postprocessing(
        self, prior: Optional[dict[str, tuple[Any, ...]]] = None
    ) -> None:
        pending = self._pending_daily_work(self.player_state)
        if prior is not None:
            pending = {key: source for key, source in pending.items() if prior.get(key) == source}
        if not pending:
            return
        logger.info("Daily post-processing retry pending for %d day(s)", len(pending))
        for event_id in pending:
            self._queue_daily_postprocessing(event_id)

    def _queue_daily_postprocessing(self, event_id: str) -> None:
        """Submit non-blocking summary/world extraction for one committed day."""
        self._daily_postprocessor.submit(self._process_daily_record, event_id, defer_period=True)

    def cancel_period_summaries(self) -> None:
        """Prevent retired saves from calling the model for the next segment."""
        with self._period_commit_lock:
            self._period_cancelled.set()

    def resume_period_summaries(self) -> None:
        """An old in-flight reduction keeps its cancelled token across reattachment."""
        # Projection recovery may attach a lightweight loop before any
        # postprocessing workers have been initialized.
        if not hasattr(self, "_period_commit_lock"):
            self._period_commit_lock = RLock()
        if not hasattr(self, "_period_cancelled") or self._period_cancelled.is_set():
            self._period_cancelled = Event()

    def _extract_daily_enrichment(
        self, state: PlayerState, record: dict[str, Any], threads: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        story = str(record.get("event_description") or "")
        choice = str(record.get("choice") or "")
        day_index = record.get("day_index", 0)
        cast = _collect_available_people(state.character_settings)
        allowed = {str(p.get("name")) for p in cast}
        allowed.add(state.player_name)
        causes = pending_consequences(
            [day for day in state.day_history
             if isinstance(day, dict) and day.get("day_index", 0) < day_index],
            scene=f"{story} {choice}",
            allowed=allowed,
        )
        with ThreadPoolExecutor(max_workers=3) as executor:
            narrative_future = executor.submit(
                self.story_service.compress_narrative,
                story,
                choice,
                threads,
                **({"pending_causes": causes} if causes else {}),
            )
            world_future = executor.submit(
                self.story_service.extract_world_updates,
                story,
                choice,
                state.established_facts,
                state.character_habits,
            )
            entities_future = executor.submit(self._recognize_daily_entities, state)
            narrative = narrative_future.result()
            world = world_future.result()
            entities = entities_future.result()
        # Fallback prose and a failed extraction with seven empty categories
        # must not be mistaken for a verified day with no world changes.
        if narrative.get("extraction_failed") or world.get("extraction_failed"):
            raise ValueError("daily narrative or world extraction failed")
        return narrative, world, entities

    def _process_daily_record(self, event_id: str, *, defer_period: bool = False) -> None:
        state = self.player_state
        if state is None:
            return
        # Daily settlements replace history entries while the model calls run.
        # Snapshot the inputs and apply results under the lock, never hold it during model I/O.
        lock = getattr(self, "_daily_mutation_lock", None) or RLock()

        from src.game.daily_enrichment import (
            daily_extraction_state, enrichment_branch, enrichment_days, settled_record_identity,
        )

        branch = enrichment_branch(state)
        source: Optional[tuple[Any, ...]] = None

        def find_record() -> Optional[dict[str, Any]]:
            if self.player_state is not state or enrichment_branch(state) != branch:
                return None
            return next(
                (
                    item
                    for item in enrichment_days(state)
                    if isinstance(item, dict) and item.get("event_id") == event_id
                    and (source is None or settled_record_identity(item) == source)
                ),
                None,
            )

        try:
            with lock:
                record = deepcopy(find_record())
                if record is None:
                    return
                source = settled_record_identity(record)
                repair = record.get("postprocessing_status") == "complete"
                if repair and not needs_period_repair(state, record):
                    return
                # A period repair or failed save with a durable receipt must
                # never re-extract an already applied patch.
                receipt = record.get("postprocessing")
                applied = isinstance(receipt, dict) and "entities_materialized" in receipt
                view = None if repair or applied else daily_extraction_state(state, record)
                if view is not None:
                    threads = NarrativeManager.daily_storyline_snapshot(view)
            extraction = None
            if view is not None:
                extraction = self._extract_daily_enrichment(view, record, threads)
            with lock:
                record = find_record()
                if record is None or (not repair and record.get("postprocessing_status") == "complete"):
                    return
                if extraction is not None:
                    from src.game.daily_enrichment import apply_daily_enrichment

                    apply_daily_enrichment(state, record, *extraction)
                # A period save can replace the entire day list as soon as
                # this lock is released. Never expose a pending applied patch.
                record["postprocessing_status"] = "complete"
                record.pop("postprocessing_error", None)
        except Exception as exc:
            with lock:
                record = find_record()
                if record is None or record.get("postprocessing_status") == "complete":
                    return
                record["postprocessing_status"] = "failed"
                record["postprocessing_error"] = str(exc)
            logger.warning("Daily post-processing failed for %s: %s", event_id, exc)

        # Daily world updates and pending consequences are useful immediately.
        # Commit them before potentially slow period generation. A missing
        # period is independently retryable, even for old days without receipts.
        if not repair and not self._persist_daily_postprocess_state():
            with lock:
                record = find_record()
                if record is None or record.get("postprocessing_status") != "complete":
                    return
                record["postprocessing_status"] = "failed"
                record["postprocessing_error"] = (
                    "daily post-processing persistence was not confirmed"
                )
            if not self._persist_daily_postprocess_state():
                logger.warning(
                    "Daily post-processing failure state was not persisted for %s",
                    event_id,
                )
            return
        with lock:
            record = find_record()
            if record is None or record.get("postprocessing_status") != "complete":
                return
            if not needs_period_repair(state, record):
                return
            record = deepcopy(record)
        if defer_period:
            self._period_postprocessor.submit(self._process_period, record, state)
        else:
            self._process_period(record, state)

    @property
    def _approved_period(self) -> Optional[tuple[str, Dict[str, Any]]]:
        """Only approved prose, never a refusal, can cross a chapter boundary."""
        pending = self._pending_period
        if pending and isinstance(pending.result, dict):
            return pending.key, pending.result
        return None

    def _process_period(self, record: Dict[str, Any], state: PlayerState) -> None:
        event_id = record.get("event_id")
        persisted = None

        def publish(pending: _PeriodWrite) -> None:
            # The reduction holds the mutation lock from source check through save.
            nonlocal persisted
            self._pending_period = pending
            try:
                persisted = self._persist_daily_postprocess_state()
            finally:
                self._pending_period = None

        try:
            if not self._generate_daily_milestone_summaries(record, source_state=state, on_result=publish):
                return
            if persisted is None:
                if self.player_state is not state:
                    return
                persisted = self._persist_daily_postprocess_state()
            if not persisted:
                logger.warning("Period summary persistence unconfirmed for %s", event_id)
        except Exception as exc:
            logger.warning("Period summary retry deferred for %s (%s)", event_id, type(exc).__name__)

    def _persist_daily_postprocess_state(self) -> bool:
        """Persist enrichment state and require an explicit success result."""
        persist = getattr(self, "_daily_postprocess_persist_callback", None)
        if not callable(persist):
            logger.error("Daily post-processing has no persistence callback")
            return False
        try:
            return bool(persist())
        except Exception as exc:
            logger.warning("Daily post-processing persistence failed: %s", exc)
            return False

    def _recognize_daily_entities(self, snapshot: PlayerState) -> Dict[str, Any]:
        """Recognize recurring entities off the choice path for later collection use."""
        from src.game.daily_enrichment import entity_recognition_source

        state = entity_recognition_source(snapshot, self.player_state)
        if state is None:
            return {"items": [], "characters": [], "landmarks": []}
        ai_client = getattr(self.ai_generator, "ai_client", None)

        from src.services.entity_recognition_history import (
            build_entity_recognition_history,
        )
        from src.services.entity_recognition_service import EntityRecognitionService

        settings = state.character_settings or {}
        protagonist = state.player_name or settings.get("player_name", "")
        existing_characters = list(state.characters.keys())
        if protagonist:
            existing_characters.append(protagonist)
        service = EntityRecognitionService(ai_client)
        return service.recognize_from_history(
            round_history=build_entity_recognition_history(state),
            existing_items=list(state.items.keys()),
            existing_characters=existing_characters,
            existing_landmarks=list(state.landmarks.keys()),
            min_appearances=max(1, len(state.day_history) // 15),
            language=self.language,
        )

    def _generate_daily_milestone_summaries(
        self, record: Dict[str, Any], *, source_state: Optional[PlayerState] = None,
        on_result: Optional[Callable[[_PeriodWrite], None]] = None,
    ) -> bool:
        """Return False when an in-flight summary lost its source window."""
        from src.game.daily_enrichment import (
            daily_decision, daily_prose, four_week_declines, four_week_key,
            settled_record_identity, summary_source, summary_window,
        )
        from src.services.life_history import is_completed_day

        milestones = record.get("summary_milestones") or []
        yearly = "yearly" in milestones
        state = self.player_state
        if source_state is not None and source_state is not state:
            return False
        if state is None or not (yearly or "long_term" in milestones):
            return True

        # Queued work may run days later or be retried on load. Migrated games
        # can have sparse day indexes, so a slice of the last N rows is unsafe.
        end = int(record["day_index"])
        start = max(0, end + 1 - (365 if yearly else 28))
        lock = getattr(self, "_daily_mutation_lock", None) or RLock()

        def target() -> list[dict[str, Any]]:
            return state.yearly_summaries if yearly else state.four_week_summaries

        def already_stored() -> bool:
            return stored_period(target(), end, yearly) is not None

        cancelled = getattr(self, "_period_cancelled", None)

        def current() -> bool:
            return self.player_state is state and not (cancelled and cancelled.is_set())

        with lock:
            if not current():
                return False
            if already_stored():
                return True
            records, periods = deepcopy(summary_window(state, start, end, yearly))
            source = summary_source(records, periods, yearly)
            if not any(
                isinstance(day, dict) and is_completed_day(state, day)
                and settled_record_identity(day) == settled_record_identity(record)
                for day in state.day_history
            ):
                return False

            key = None
            if (not yearly and state.timeline_version == 2 and (end + 1) % 28 == 0
                    and isinstance(self.ai_generator, EventGenerator) and get_feature("four_week_retry_limit")):
                key = four_week_key(state, self.language, end, source)
                if key and len(four_week_declines(state, end, key)) >= 2:
                    return False

        date_info = {
            "start_date": (state.timeline or {}).get("start_date"),
            "current_date": record.get("story_date"),
            "completed_days": end + 1,
            "timeline_version": 2,
        }
        guard: dict[str, Any] = {"is_current": current} if isinstance(self.ai_generator, EventGenerator) else {}
        declined = Event() if key else None
        if declined is not None:
            guard["on_declined"] = declined.set
        if not yearly:
            summary_text = self.ai_generator.generate_four_week_summary(
                [daily_prose(item) for item in records],
                [
                    {
                        "choice": daily_decision(item)[0],
                        "story_continuation": daily_decision(item)[1],
                        "is_custom": item.get("is_custom", False),
                        "_summary_only": daily_prose(item, allow_summary=False) != daily_prose(item),
                        "transition_text": item.get("transition_text", ""),
                        "effects": item.get("effects_applied", {}),
                        "story_date": item.get("story_date"),
                    }
                    for item in records
                ],
                state.character_settings,
                self.language,
                game_date_info=date_info,
                **guard,
            )
        else:
            # Thirteen 28-day summaries leave the last day uncovered. Include
            # that day and any missing periods directly from accepted history.
            covered: set[int] = set()
            summaries = []
            for item in periods:
                first, last = item["start_day"], item["end_day"]
                if covered.isdisjoint(range(first, last + 1)):
                    summaries.append(item)
                    covered.update(range(first, last + 1))
            for item in records:
                day = item["day_index"]
                if day not in covered:
                    choice_label = "玩家选择" if self.language == "zh" else "Player choice"
                    event = daily_prose(item)
                    choice = item.get("choice") or ""
                    transition = item.get("transition_text") or ""
                    summaries.append(
                        {
                            "start_day": day,
                            "end_day": day,
                            "summary": "\n".join(filter(None, (
                                event, f"{choice_label}: {choice}" if choice else "", transition,
                            ))),
                        }
                    )
            summaries.sort(key=lambda item: item["start_day"])
            summary_text = self.ai_generator.generate_yearly_summary(
                summaries,
                state.character_settings,
                start_week=start // 7,
                end_week=end // 7,
                language=self.language,
                game_date_info=date_info,
                **guard,
            )
        # Settlement swaps lists during model I/O. Write to the current list
        # in chronological order so an old retry cannot become the latest entry.
        with lock:
            if not current():
                return False
            if already_stored():
                return True
            if source != summary_source(*summary_window(state, start, end, yearly), yearly):
                return False
            if not usable_summary(summary_text):
                if (key and on_result is not None and cancelled is not None
                        and declined is not None and declined.is_set()):
                    # Only the same chapter can commit this attempt. Never stage it on live state.
                    on_result(_PeriodWrite(key, cancelled, _DeclineReceipt(end, uuid4().hex)))
                    return current()
                raise ValueError("incomplete_period_summary")
            item = {
                "start_day": start,
                "end_day": end,
                "summary": summary_text,
                "date_info": date_info,
                "timeline_version": 2,
            }
            if key and on_result is not None and cancelled is not None:
                # A reattached loop must not inherit an old worker's cancelled result.
                on_result(_PeriodWrite(key, cancelled, item))
                if not current():
                    return False
                if already_stored():
                    return True
            if not yearly:
                state.four_week_rejections.pop(str(end), None)
            store_period(target(), item)
            return True

    def generate_weekly_event(
        self,
        stream_callback: Optional[Callable[[str], None]] = None,
        force: bool = False,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> Optional[GameEvent]:
        """
        Generate an event for the current week.
        Events are generated every week.

        Args:
            stream_callback: Optional callback function to receive streaming text chunks
            force: Whether to force generation even if already generated this week

        Returns:
            GameEvent object, or None if already generated this week

        Raises:
            ValueError: If generation fails
        """
        if not self.player_state:
            raise ValueError("Game not started.")

        current_week = self.player_state.week

        # ★ 显示用周数（人类可读，从1开始）
        week_display = (
            f"第{current_week + 1}周" if current_week is not None else "未知周"
        )
        logger.debug(
            f"Generating weekly event: {week_display}, last_event_week={self.last_event_week}, force={force}"
        )

        # Check if we've already generated event for this week (unless force is True)
        if self.last_event_week >= current_week and not force:
            logger.debug(
                f"Already generated event for 第{current_week + 1}周 (last_event_week={self.last_event_week}), skipping"
            )
            return None

        # Check for milestone events first (bypass for force)
        if self.player_state.week in self.milestone_weeks and not force:
            logger.debug(
                f"Checking for milestone event at 第{self.player_state.week + 1}周"
            )
            event = self._generate_milestone_event()
            if event:
                logger.info(
                    f"Generated milestone event for 第{self.player_state.week + 1}周"
                )
                self.current_event = event
                self.last_event_week = current_week
                return event

        # Generate regular weekly event
        logger.debug(f"Generating regular event for 第{self.player_state.week + 1}周")
        try:
            state_dict = self.player_state.to_dict()
            character_settings = state_dict.get("character_settings", {})

            four_week_summary, yearly_summary = self._select_display_summary_context()

            event = self.ai_generator.generate_event(
                state_dict,
                self.language,
                week=self.player_state.week,
                character_settings=character_settings,
                stream_callback=stream_callback,
                force=force,
                four_week_summary=four_week_summary,
                yearly_summary=yearly_summary,
                game_date_info=self.player_state.get_game_date_info(),
                pending_storylines=self.player_state.pending_storylines,
                established_facts=self.player_state.established_facts,
                last_event_concluded=self.player_state.last_event_concluded,
                last_round_full_story=self.player_state.last_round_full_story,
                activated_foreshadowing=NarrativeManager.select_foreshadowing_seed(
                    self.player_state
                ),
                character_habits=self.player_state.character_habits,
                status_callback=status_callback,
            )

            if not event:
                raise StoryGenerationFailure("AI generator returned no weekly event")

            self.current_event = event

            # Save current event to player state for persistence
            self.player_state.current_event_data = event.model_dump()

            # Mark that we've generated an event for this week
            self.last_event_week = current_week

            if self.event_callback:
                self.event_callback(event, self.player_state)

            logger.debug(
                f"Successfully generated event for 第{self.player_state.week + 1}周"
            )
            return event

        except StoryGenerationFailure:
            raise
        except Exception as e:
            logger.error(f"Failed to generate event: {str(e)}", exc_info=True)
            raise StoryGenerationFailure(f"Weekly event generation failed: {e}") from e

    def make_choice(self, option_index: int) -> Dict[str, Any]:
        """
        Process a player's choice.

        Args:
            option_index: Index of the chosen option (0-based)

        Returns:
            Dictionary with result information
        """
        if not self.player_state:
            raise ValueError("Game not started.")

        if not self.current_event:
            raise ValueError("No current event. Generate an event first.")

        # Convert GameEvent options to dict format
        event_options = [
            {"text": opt.text, "effects": opt.effects}
            for opt in self.current_event.options
        ]

        result = process_decision(
            self.player_state,
            self.current_event.event_description,
            option_index,
            event_options,
            self.language,
            generate_result_text=True,
            ai_generator=self.ai_generator,
        )

        # Clear current event data after choice is made
        self.player_state.current_event_data = None

        if self.result_callback:
            self.result_callback(result, self.player_state)

        return result

    def advance_to_next_week(self) -> bool:
        """
        Advance to the next week.
        Also handles saving stories and generating summaries.

        Returns:
            True if game continues, False if game over
        """
        if not self.player_state:
            raise ValueError("Game not started.")

        current_week = self.player_state.week

        # Save current story to history before advancing
        if self.current_event:
            date_info = self.player_state.get_game_date_info()
            story_entry = {
                "week": current_week,
                "story": self.current_event.event_description,
                "date_info": date_info,
            }
            self.player_state.story_history.append(story_entry)

            # Parallel post-processing (feature-gated)
            if get_feature("parallel_postprocessing"):
                self._run_parallel_postprocessing(self.current_event.event_description)

        # Apply weekly decay if applicable
        self._apply_weekly_decay()

        # Advance week
        self.player_state.advance_week()
        new_week = self.player_state.week

        # Check if we need to generate 4-week summary (every 4 weeks, i.e., week 4, 8, 12...)
        if new_week > 0 and new_week % 4 == 0:
            self._generate_four_week_summary(new_week)

        # Check if we need to generate yearly summary (every 48 weeks, i.e., week 48, 96, 144...)
        if new_week > 0 and new_week % 48 == 0:
            self._generate_yearly_summary(new_week)

        # Clear current event
        self.current_event = None
        self.player_state.current_event_data = None

        # Check if game is over
        if self.player_state.is_game_over():
            logger.info(
                f"Game ended at age {self.player_state.age}, 第{self.player_state.week + 1}周"
            )
            return False

        return True

    def _generate_four_week_summary(self, current_week: int) -> None:
        """
        Generate a summary for the past 4 weeks.

        Args:
            current_week: Current week number (just advanced to)
        """
        if not self.player_state:
            return

        from src.services.life_history import life_history

        start_week = current_week - 4
        owner = self.player_state

        def window() -> list[dict[str, Any]]:
            return [
                entry for entry in life_history(owner, for_review=True)
                if start_week <= entry["week"] < current_week
            ]

        records = window()
        # Keep the actual transition with its event. The separate choices
        # list omits records without a choice and is not positionally aligned.
        stories = [
            "\n".join(filter(None, (entry["story_text"], entry.get("transition_text"))))
            for entry in records
        ]
        decisions = [
            {"week": entry["week"], "choice": entry["choice_text"], "effects": entry.get("effects", {})}
            for entry in records if entry.get("choice_text")
        ]

        if not any(stories) and not decisions:
            return

        try:
            character_settings = self.player_state.character_settings
            summary_text = self.ai_generator.generate_four_week_summary(
                stories,
                decisions,
                character_settings,
                self.language,
                game_date_info=self.player_state.get_game_date_info(),
            )

            if self.player_state is not owner or window() != records or not usable_summary(summary_text):
                return
            summary_entry = {
                "start_week": start_week,
                "end_week": current_week - 1,
                "summary": summary_text,
                "date_info": (
                    self.player_state.get_game_date_info() if self.player_state else {}
                ),
            }
            self.player_state.four_week_summaries.append(summary_entry)
            logger.info(
                f"Generated 4-week summary for 第{start_week + 1}周-第{current_week}周"
            )

        except Exception as e:
            logger.error(f"Failed to generate 4-week summary: {e}")

    def _generate_yearly_summary(self, current_week: int) -> None:
        """
        Generate a yearly summary (every 48 weeks).

        Args:
            current_week: Current week number (just advanced to)
        """
        if not self.player_state:
            return

        # Get 4-week summaries from the past 48 weeks (up to 12 summaries)
        start_week = current_week - 48
        relevant_summaries = weekly_year_material(
            self.player_state.four_week_summaries, start_week, current_week,
        )

        if not relevant_summaries:
            return

        try:
            character_settings = self.player_state.character_settings
            summary_text = self.ai_generator.generate_yearly_summary(
                relevant_summaries,
                character_settings,
                start_week,
                current_week - 1,
                self.language,
                game_date_info=self.player_state.get_game_date_info(),
            )

            if not usable_summary(summary_text):
                return
            summary_entry = {
                "start_week": start_week,
                "end_week": current_week - 1,
                "summary": summary_text,
                "date_info": (
                    self.player_state.get_game_date_info() if self.player_state else {}
                ),
            }
            self.player_state.yearly_summaries.append(summary_entry)
            logger.info(
                f"Generated yearly summary for 第{start_week + 1}周-第{current_week}周"
            )

        except Exception as e:
            logger.error(f"Failed to generate yearly summary: {e}")

    def _apply_weekly_decay(self) -> None:
        """Apply weekly resource decay if conditions are met."""
        if not self.player_state:
            return

        # Decay energy if too low (no rest)
        if self.player_state.energy < 30:
            self.player_state.update(energy=-settings.ENERGY_DECAY)

        # Decay mood if too low (stressed)
        if self.player_state.mood < 30:
            self.player_state.update(mood=-settings.MOOD_DECAY)

    def generate_summary(self, weeks: int = 10) -> Dict[str, Any]:
        """
        Generate a summary for the past N weeks (user-triggered).

        Args:
            weeks: Number of weeks to summarize (default: 10)

        Returns:
            Summary dictionary
        """
        if not self.player_state:
            raise ValueError("Game not started.")

        from src.game.daily_timeline import narrative_week
        from src.services.life_history import life_history

        history = life_history(self.player_state, max(1, weeks))
        current_week = history[-1]["week"] if history else narrative_week(self.player_state)
        start_week = history[0]["week"] if history else max(0, current_week - max(1, weeks) + 1)
        period_decisions = [
            {"week": entry["week"], "event": entry["story_text"],
             "choice": entry.get("choice_text", ""), "transition_text": entry.get("transition_text", "")}
            for entry in history
        ]

        if not period_decisions:
            return {
                "start_week": start_week,
                "end_week": current_week,
                "summary": (
                    "这段时间没有做出任何决策。"
                    if self.language == "zh"
                    else "No decisions made during this period."
                ),
                "highlights": [],
            }

        start_state = self.player_state.to_dict()
        summary = self.yearly_summary_gen.generate_summary(
            year=current_week // 48 + 1,
            period_summary=True,
            start_week=start_week,
            end_week=current_week,
            start_state=start_state,
            end_state=self.player_state,
            monthly_summaries=[],  # No monthly summaries in pure weekly mode
            decisions=period_decisions,
            language=self.language,
        )

        return summary

    def _generate_milestone_event(self) -> Optional[GameEvent]:
        """Generate a special milestone event."""
        # For now, return None to use regular generation
        # This can be enhanced with preset milestone events
        return None

    def _generate_fallback_event(self, is_round: bool = False) -> GameEvent:
        """Generate a simple fallback event if AI generation fails.

        Args:
            is_round: If True, use round-specific wording (e.g. day name).
        """
        logger.warning(
            f"Using {'round ' if is_round else ''}fallback event - AI generation failed!"
        )

        character_settings = (
            self.player_state.character_settings if self.player_state else {}
        )

        if is_round:
            prefix = (
                self.player_state.get_round_name(self.language)
                if self.player_state
                else "周一"
            )
        else:
            prefix = ""

        if self.language == "zh":
            if is_round:
                desc = f"{prefix}，你度过了平静的一天。生活的节奏张弛有度，你有一些时间可以自由支配。"
            else:
                desc = "你度过了一个平静的一周。"
                if character_settings and "era" in character_settings:
                    era = character_settings["era"].get("era_description", "")
                    if era:
                        desc = f"在{era}的时代背景下，你度过了一个平静的一周。"
                desc += "你有一些空闲时间，可以思考接下来该做什么。"

            return GameEvent(
                event_description=desc,
                options=[
                    EventOption(
                        text=(
                            "保持现状，继续前进" if not is_round else "继续保持现有节奏"
                        ),
                        effects={
                            "energy": 0 if is_round else 5,
                            "mood": 5,
                            "knowledge": 0,
                        },
                    ),
                    EventOption(
                        text="思考人生方向" if not is_round else "尝试做点不一样的事",
                        effects={"energy": -5, "mood": 0, "knowledge": 5},
                    ),
                ],
            )
        else:
            if is_round:
                desc = f"{prefix}, you had a quiet day. Life flows at a steady pace, and you have some time for yourself."
            else:
                desc = "You had a quiet week. You have some free time to think about what to do next."

            return GameEvent(
                event_description=desc,
                options=[
                    EventOption(
                        text=(
                            "Keep status quo and move forward"
                            if not is_round
                            else "Maintain the current rhythm"
                        ),
                        effects={
                            "energy": 0 if is_round else 5,
                            "mood": 5,
                            "knowledge": 0,
                        },
                    ),
                    EventOption(
                        text=(
                            "Reflect on life direction"
                            if not is_round
                            else "Try something different"
                        ),
                        effects={"energy": -5, "mood": 0, "knowledge": 5},
                    ),
                ],
            )

    def _run_parallel_postprocessing(self, story_text: str) -> None:
        """Run parallel post-processing for the current story turn.

        Only called when feature flag 'parallel_postprocessing' is enabled.
        """
        if not self.player_state:
            return

        # Lazy-init the processor
        if self._parallel_postprocessor is None:
            self._parallel_postprocessor = ParallelPostProcessor()

        # Determine the last choice text (from most recent decision)
        choice = ""
        if self.player_state.decision_history:
            last_decision = self.player_state.decision_history[-1]
            choice = last_decision.get("choice_text", "")

        try:
            pp_result = self._parallel_postprocessor.process(
                player_state=self.player_state,
                story_text=story_text,
                choice=choice,
                language=self.language,
                summary_generator=self.ai_generator,
                world_model_updater=self.world_updater,
            )
            if pp_result.errors:
                logger.warning(
                    "Parallel post-processing completed with errors: %s",
                    pp_result.errors,
                )
            else:
                logger.debug("Parallel post-processing completed successfully")
        except Exception as e:
            logger.error("Parallel post-processing failed: %s", e, exc_info=True)

    def shutdown(self) -> None:
        """Shutdown managed resources (e.g. thread pool)."""
        self.cancel_period_summaries()
        if self._parallel_postprocessor is not None:
            self._parallel_postprocessor.shutdown()
            self._parallel_postprocessor = None
        self._daily_postprocessor.shutdown(wait=False, cancel_futures=True)
        self._period_postprocessor.shutdown(wait=False, cancel_futures=True)

    def get_state(self) -> Optional[PlayerState]:
        """Get current player state."""
        return self.player_state

    def is_game_over(self) -> bool:
        """Check if game has ended."""
        if not self.player_state:
            return False
        return self.player_state.is_game_over()

    def get_progress(self) -> Dict[str, Any]:
        """Get game progress information."""
        if not self.player_state:
            return {}

        from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline

        if is_daily_timeline(self.player_state):
            timeline = normalize_daily_timeline(self.player_state.timeline)
            return {
                **timeline,
                "week": timeline["day_index"] // 7,
                "age": self.player_state.age,
                "progress_percent": (
                    timeline["completed_days"] / timeline["total_days"]
                )
                * 100,
            }
        return {
            "week": self.player_state.week,
            "total_weeks": settings.TOTAL_WEEKS,
            "age": self.player_state.age,
            "progress_percent": (self.player_state.week / settings.TOTAL_WEEKS) * 100,
        }
