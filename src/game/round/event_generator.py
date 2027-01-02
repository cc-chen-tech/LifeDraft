"""Round event generation service.

Handles the generation of events for each round in the game.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional, cast

from config.feature_flags import get_feature, protect_narrative_candidates
from config.prompts._helpers import (
    _build_available_people_constraint,
    _build_era_anachronism_constraints,
    _build_full_character_context,
    _collect_available_people,
    build_realistic_modern_world_boundary,
)
from config.prompts.story_prompts import (
    _build_protagonist_identity_instruction,
    _build_zh_chapter_constraint,
    _extract_gender_text,
    _round_name,
    _zh_timeline_title,
    build_current_story_facts,
    build_daily_story_mode_constraint,
    resolve_protagonist_name,
)
from src.ai.budgets import (
    RELATIONSHIP_PERSON_ATTEMPTS,
    GenerationCallTracker,
    GenerationOperation,
    NarrativeKind,
    length_correction,
    resolve_display_budget,
    resolve_narrative_budget,
    round_provider_budget,
    resolve_option_length_requirement,
    resolve_prompt_length_requirement,
)
from src.ai.daily_replay import repeats_daily_story
from src.ai.daily_scene import active_thread_source, next_day_actions, recent_decisions
from src.ai.generation_budget import get_generation_budget
from src.ai.models import EventOption, GameEvent, StoryDeliveryNotice
from src.ai.narrative_body import narrative_body
from src.ai.option_generator import OptionGenerator
from src.ai.provider_attempts import AuxiliaryBudget
from src.ai.story_exceptions import CurrentStoryRetained, GenerationFailureCode, StoryGenerationFailure
from src.ai.story_validation import ValidationFinding, findings_from_legacy
from src.game.daily_chapter_length import daily_chapter_length
from src.game.daily_generation_intent import is_complete_daily_event, saved_daily_story
from src.game.daily_timeline import is_daily_timeline, is_first_daily_day, narrative_week
from src.game.narrative_manager import NarrativeManager
from src.game.relationship_authority import (
    build_required_cast_constraints,
    extract_required_key_people,
)
from src.observability.story_policy_shadow import observe_story
from src.observability.story_delivery import (
    bind_delivery_worker,
    model_phase,
    note_existing,
    note_option_fallback,
    scheduled_attempt,
    scheduled_result,
)

logger = logging.getLogger(__name__)


def _parse_scheduled_response(text: str) -> Optional[dict[str, Any]]:
    """A partial array or a repeated story field cannot identify the accepted draft."""

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, value in pairs:
            fields[key] = None if key in fields else value
        return fields

    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip().removeprefix("json").strip()
    try:
        data = json.loads(text, object_pairs_hook=unique_fields)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def apply_daily_event_metadata(
    event: GameEvent, player_state: Any, *, language: str = "zh", resume: bool = False
) -> GameEvent:
    """Stamp every daily event path, including scheduled-event fast paths."""
    from src.game.daily_transition import prepare_daily_option_transitions

    if is_daily_timeline(player_state):
        timeline = player_state.timeline
        length = daily_chapter_length(
            player_state, language, published_story=event.event_description if resume else None
        )
        event.published_chapter_length = "listen" if length == "listen" else None
        event.options = prepare_daily_option_transitions(
            event.options, player_state, language=language
        )
        event.event_id = f"day-{timeline['day_index']}-{uuid.uuid4().hex}"
        event.revision = 1
        event.story_date = timeline["current_date"]
    return event


class _LocallyFilledOptions(list[dict[str, Any]]):
    """The session stores this list in memory. Its notice follows only this batch."""

    def __init__(self, options: list[dict[str, Any]], notice: StoryDeliveryNotice) -> None:
        super().__init__(options)
        self.notice = notice.model_copy()


class RoundEventGenerator:
    """Service for generating round events.

    This service handles:
    - Event generation with context building
    - Timeout handling and concurrency control
    - Fallback event generation
    """

    def __init__(
        self,
        player_state_getter: Callable[[], Any],
        ai_generator: Any,
        language_getter: Callable[[], str],
        character_introduction_service: Any,
        summary_selector: Any,
        relationship_service: Any,
        event_callback: Optional[Callable[[GameEvent, Any], None]] = None,
    ):
        """
        Args:
            player_state_getter: Function that returns current player state
            ai_generator: EventGenerator instance
            language_getter: Function that returns current language
            character_introduction_service: CharacterIntroductionService instance
            summary_selector: HistoricalSummarySelector instance
            relationship_service: RelationshipMCPService instance
            event_callback: Optional callback when event is generated
        """
        self._get_player_state = player_state_getter
        self.ai_generator = ai_generator
        self._get_language = language_getter
        self.character_introduction_service = character_introduction_service
        self.summary_selector = summary_selector
        self.relationship_service = relationship_service
        self.event_callback = event_callback

        # Generation state
        self._generating: bool = False
        self._generating_start_time: Optional[float] = None
        # P0-并发修复：check-then-set 生成标志改为原子操作，防止两个线程
        # 同时通过检查并都开始生成（重复计费/状态竞态）。
        self._generation_guard = threading.Lock()
        self._GENERATION_TIMEOUT: float = 120.0  # seconds
        self._OPTIONS_ONLY_TIMEOUT: float = 75.0  # seconds
        self._current_event: Optional[GameEvent] = None
        self._player_state_override: Optional[Any] = None

    @staticmethod
    def _log_stale_world_constraint_downgrade(
        *,
        game_id: Any,
        day_index: Any,
        categories: tuple[str, ...],
        reason: Optional[str],
    ) -> None:
        """Emit one structured warning for the whole stale-world downgrade."""

        logger.warning(
            "stale_world_constraint_downgraded game_id=%s day_index=%s "
            "categories=%s reason=%s",
            game_id,
            day_index,
            ",".join(categories),
            reason,
        )

    @staticmethod
    def _persist_long_context_snapshots(
        player_state: Any, generated_state: Dict[str, Any]
    ) -> None:
        """Copy derived snapshots from the generation dict back into saved state."""
        snapshots = generated_state.get("long_context_snapshots")
        if isinstance(snapshots, list):
            player_state.long_context_snapshots = snapshots

    @staticmethod
    def _prompt_context(player_state: Any) -> Dict[str, Any]:
        """Use the projected state when available, preserving legacy state adapters."""
        prompt_context = getattr(player_state, "to_prompt_context", None)
        if callable(prompt_context):
            return cast(Dict[str, Any], prompt_context())
        return cast(Dict[str, Any], player_state.to_dict())

    @property
    def player_state(self) -> Any:
        if self._player_state_override is not None:
            return self._player_state_override
        return self._get_player_state()

    @property
    def language(self) -> str:
        return self._get_language()

    @property
    def current_event(self) -> Optional[GameEvent]:
        return self._current_event

    @current_event.setter
    def current_event(self, value: Optional[GameEvent]) -> None:
        self._current_event = value

    def _clear_generating_flag(self) -> None:
        """原子化清除生成标志（P0-并发修复：避免与置位竞态）。"""
        with self._generation_guard:
            self._generating = False
            self._generating_start_time = None

    def generate_round_event(
        self,
        stream_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[Any], None]] = None,
        session: Optional[Any] = None,
        force_regenerate: bool = False,
        operation_id: Optional[str] = None,
    ) -> Optional[GameEvent]:
        """Generate one event, isolating all daily candidate side effects."""
        live_state = self.player_state

        def discard_candidate_chunk(_chunk: str) -> None:
            """Keep generator output private until the returned event is accepted."""

        if not is_daily_timeline(live_state) or not callable(
            getattr(live_state, "model_copy", None)
        ):
            event = self._generate_round_event_impl(
                stream_callback=discard_candidate_chunk,
                status_callback=status_callback,
                session=session,
                operation_id=operation_id,
            )
            if event is not None and stream_callback is not None:
                stream_callback(event.event_description)
            return event

        operation_id = operation_id or uuid.uuid4().hex
        original_state = live_state.model_copy(deep=True)
        staged_state = original_state.model_copy(deep=True)
        original_event = (
            self._current_event.model_copy(deep=True)
            if self._current_event is not None
            else None
        )
        original_timeline = deepcopy(getattr(live_state, "timeline", None))
        original_callback = self.event_callback
        before_people = self._relationship_people_names(live_state)

        if force_regenerate:
            staged_state.current_event_data = None
            self._current_event = None

        logger.info(
            "Daily generation transaction started operation_id=%s game_id=%s day_index=%s",
            operation_id,
            getattr(staged_state, "game_id", None),
            (getattr(staged_state, "timeline", {}) or {}).get("day_index"),
        )
        self._player_state_override = staged_state
        self.event_callback = None
        written: Optional[set[tuple[str, Optional[str]]]] = None
        try:
            with self.character_introduction_service.use_player_state(staged_state):
                event = self._generate_round_event_impl(
                    stream_callback=discard_candidate_chunk,
                    status_callback=status_callback,
                    session=session,
                    operation_id=operation_id,
                )
            if event is None:
                raise StoryGenerationFailure("AI generator returned no round event")

            # Missing days also use force_regenerate. A local opening may fill
            # a gap, but cannot replace a playable chapter or reach its stream.
            if (
                force_regenerate
                and event.delivery_notice is not None
                and event.delivery_notice.code == "SAFE_FIRST_DAY_FALLBACK"
                and (
                    is_complete_daily_event(original_event)
                    or saved_daily_story(original_state) is not None
                )
            ):
                raise CurrentStoryRetained(
                    "No replacement for the current chapter",
                    attempts_used=event.delivery_notice.attempts_used,
                    failure_code=GenerationFailureCode.RETRY_EXHAUSTED,
                )

            introduced_people = (
                self._relationship_people_names(staged_state) - before_people
            )
            missing_people = sorted(
                name
                for name in introduced_people
                if name and name not in event.event_description
            )
            if missing_people:
                raise StoryGenerationFailure(
                    "introduced character missing from accepted story: "
                    + ", ".join(missing_people)
                )

            if getattr(live_state, "timeline", None) != original_timeline:
                raise StoryGenerationFailure("stale daily generation transaction")

            written = self._apply_daily_changes(live_state, original_state, staged_state)
            self._current_event = event.model_copy(deep=True)
            if original_callback:
                original_callback(self._current_event, live_state)
            logger.info(
                "Daily generation transaction committed operation_id=%s game_id=%s "
                "event_id=%s revision=%s introduced=%s",
                operation_id,
                getattr(live_state, "game_id", None),
                getattr(self._current_event, "event_id", None),
                getattr(self._current_event, "revision", None),
                len(introduced_people),
            )
            if stream_callback is not None:
                stream_callback(self._current_event.event_description)
            return self._current_event
        except Exception:
            if written:
                self._apply_daily_changes(live_state, staged_state, original_state, written)
            self._current_event = original_event
            logger.info(
                "Daily generation transaction rolled back operation_id=%s game_id=%s",
                operation_id,
                getattr(live_state, "game_id", None),
            )
            raise
        finally:
            self.event_callback = original_callback
            self._player_state_override = None

    @staticmethod
    def _apply_daily_changes(
        target: Any,
        before: Any,
        after: Any,
        only: Optional[set[tuple[str, Optional[str]]]] = None,
    ) -> set[tuple[str, Optional[str]]]:
        """Merge disjoint affinity changes and undo only writes this candidate owns."""
        written: set[tuple[str, Optional[str]]] = set()
        missing = object()
        for field_name in type(target).model_fields:
            old = getattr(before, field_name)
            new = getattr(after, field_name)
            if old == new:
                continue
            live = getattr(target, field_name)
            if field_name == "relationships":
                # Background recognition and new cast introductions share this
                # dictionary. Preserve live edits even during callback rollback.
                for name in old.keys() | new.keys():
                    if only is not None and (field_name, name) not in only:
                        continue
                    previous = old.get(name, missing)
                    value = new.get(name, missing)
                    if previous == value or live.get(name, missing) != previous:
                        continue
                    if value is missing:
                        live.pop(name, None)
                    else:
                        live[name] = value
                    written.add((field_name, name))
            elif live == old and (only is None or (field_name, None) in only):
                setattr(target, field_name, deepcopy(new))
                written.add((field_name, None))
        return written

    @staticmethod
    def _relationship_people_names(player_state: Any) -> set[str]:
        settings = getattr(player_state, "character_settings", {}) or {}
        return {person["name"] for person in extract_required_key_people(settings)}

    def _round_tracker(self, *, daily: bool = False, state: Any = None) -> GenerationCallTracker:
        quality = getattr(self.ai_generator, "quality_level", None) or "expert"
        budget = resolve_narrative_budget(
            NarrativeKind.ROUND, GenerationOperation.GENERATE,
            str(getattr(quality, "value", quality)), self.language, daily_state=state,
        )
        return GenerationCallTracker(round_provider_budget(budget, daily=daily))

    def _generate_round_event_impl(
        self,
        stream_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[Any], None]] = None,
        session: Optional[Any] = None,
        operation_id: Optional[str] = None,
    ) -> Optional[GameEvent]:
        """
        Generate an event for the current round within the week.
        Uses multi-round system: each week has multiple rounds.

        Args:
            stream_callback: Optional callback for streaming story text
            status_callback: Optional callback for reporting processing status

        Returns:
            GameEvent object for the current round
        """
        player_state = self.player_state
        if not player_state:
            raise ValueError("Game not started.")

        from src.game.weekly_choices import weekly_slot_blocked

        if weekly_slot_blocked(player_state):
            raise StoryGenerationFailure(
                "Weekly choice already settled", failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
            )

        # ★ CRITICAL: Check if we already have a valid event with options
        if self._current_event and self._current_event.options:
            logger.info(
                f"Returning existing event (options count: {len(self._current_event.options)})"
            )
            note_existing()
            return self._current_event

        # Only an unfinished chapter may need a recovered menu.
        if not self._current_event or not self._current_event.options:
            current_week = player_state.week
            current_round = player_state.current_round
            # The weekly cursor stops moving after migration. Its last settled
            # story can never supply missing prose for a new calendar day.
            daily = is_daily_timeline(player_state)
            round_history = [] if daily else player_state.round_history
            last_round_full_story = "" if daily else player_state.last_round_full_story

            logger.info(
                f"[Resume Check] current_week={current_week}, current_round={current_round}, "
                f"round_history_count={len(round_history) if round_history else 0}, "
                f"has_last_round_full_story={bool(last_round_full_story)}, "
                f"has_session={session is not None}"
            )

            # Check if we can resume from existing story
            # Case 1: round_history has current round's story
            # Case 2: last_round_full_story exists and matches current round (after choice, before next round)
            existing_story = None
            resume_source = None

            if self._current_event and not self._current_event.options:
                existing_story = self._current_event.event_description
                resume_source = "partial_current_event"
                logger.info(
                    "[Resume Check] Found partial current_event story without options"
                )
            elif round_history:
                last_entry = round_history[-1]
                entry_week = last_entry.get("week")
                entry_round = last_entry.get("round")

                logger.info(
                    f"[Resume Check] last_entry: week={entry_week}, round={entry_round}, "
                    f"has_event_desc={bool(last_entry.get('event_description'))}"
                )

                # Case 1: Current round story exists in round_history
                if entry_week == current_week and entry_round == current_round:
                    # A nonblank continuation already settles this slot.
                    # Whitespace left by older saves is not part of the draft.
                    existing_story = last_entry.get("event_description", "")
                    resume_source = "round_history"
                    logger.info(
                        "[Resume Check] Found current round story in round_history"
                    )

                # Case 2: Last round is current_round - 1, and last_round_full_story exists
                # This means story was generated but choice not made yet
                # ★ CRITICAL: Only use last_round_full_story if current_event_data exists
                # This ensures the story was actually generated for the current round
                elif (
                    entry_week == current_week
                    and entry_round == current_round - 1
                    and last_round_full_story
                    and player_state.current_event_data
                ):
                    existing_story = last_round_full_story
                    resume_source = "last_round_full_story"
                    logger.info(
                        f"[Resume Check] Found story in last_round_full_story (current_round={current_round}, last_entry_round={entry_round})"
                    )

            # Also check last_round_full_story if no round_history match
            # ★ CRITICAL: Only use last_round_full_story for round 0 if current_event_data exists
            elif (
                last_round_full_story
                and current_round == 0
                and player_state.current_event_data
            ):
                existing_story = last_round_full_story
                resume_source = "last_round_full_story_only"
                logger.info(
                    "[Resume Check] Using last_round_full_story (no round_history match, round 0 with current_event)"
                )

            from src.game.weekly_choices import weekly_body_complete, weekly_source, weekly_choices_pending

            source = None
            if resume_source == "partial_current_event" and weekly_choices_pending(player_state):
                source = weekly_source(player_state)
                if (
                    source is None or source != self._current_event
                    or not weekly_body_complete(source.event_description, self.language)
                ):
                    raise StoryGenerationFailure(
                        "Unverified weekly story", failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
                    )

            if existing_story and (source is not None or len(existing_story) > 100):
                if not self._existing_story_satisfies_quick_constraints(
                    existing_story=existing_story,
                    player_state=self._prompt_context(player_state),
                    character_settings=player_state.character_settings,
                    language=self.language,
                    resume_source=resume_source or "unknown",
                ):
                    if source is not None:
                        raise StoryGenerationFailure(
                            "Saved chapter failed validation",
                            failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
                        )
                    existing_story = None
                    resume_source = None

            if existing_story and (source is not None or len(existing_story) > 100):
                # ★ Check options cache first
                cached_options = None
                cache_source = existing_story
                if session:
                    if source is not None:
                        from src.game.story_edit import story_source_digest

                        cache_source = story_source_digest(source, player_state.save_branch)
                        if source.delivery_notice:
                            cache_source += ":notice"
                    cached_options = session.get_cached_options(current_week, current_round, cache_source)
                    # The direct legacy loader also reads old, already-presented
                    # menus. The API never supplies that cache for this repair.
                    if not cached_options and source is not None and len(existing_story) > 100:
                        cached_options = session.get_cached_options(current_week, current_round, existing_story)

                if cached_options:
                    # Use cached options - instant response!
                    logger.info(
                        f"★ Resume mode (cached options): Using {len(cached_options)} cached options "
                        f"for 第{current_week + 1}周 round {current_round}"
                    )

                    # Create event with cached options
                    options = [EventOption(**opt) for opt in cached_options]
                    event = GameEvent(
                        event_description=existing_story,
                        options=options,
                    )
                    if isinstance(cached_options, _LocallyFilledOptions):
                        event.delivery_notice = cached_options.notice.model_copy()
                        note_option_fallback(1)
                    if source is not None:
                        event = self._with_weekly_source(event, source)
                    event = self._prepare_new_menu(event, player_state, resume=True)

                    self._current_event = event
                    player_state.current_event_data = event.model_dump()

                    if self.event_callback:
                        self.event_callback(event, player_state)

                    logger.info(
                        f"★ Resume mode complete (cached): Returned {len(options)} options instantly"
                    )
                    note_existing()
                    return event

                # No cache - generate options
                logger.info(
                    f"★ Resume mode detected ({resume_source}): Found existing story for 第{current_week + 1}周 "
                    f"round {current_round} ({len(existing_story)} chars), generating options only"
                )

                with self._generation_guard:
                    self._generating = True
                    self._generating_start_time = time.time()

                try:
                    if status_callback:
                        status_callback("generating_options")

                    generated_event: GameEvent = (
                        self._generate_options_only_with_timeout(
                            existing_story=existing_story,
                            player_state=player_state,
                            require_model=source is not None,
                        )
                    )
                    notice = None
                    if resume_source == "partial_current_event":
                        notice = self._fill_unseen_controls(generated_event, player_state)
                        if notice:
                            generated_event.delivery_notice = notice
                    if source is not None:
                        generated_event = self._with_weekly_source(generated_event, source)
                    generated_event = self._prepare_new_menu(generated_event, player_state, resume=True)

                    # ★ Cache the generated options
                    if session and generated_event.options:
                        rows = [opt.model_dump() for opt in generated_event.options]
                        if notice:
                            rows = _LocallyFilledOptions(rows, notice)
                        session.set_cached_options(current_week, current_round, rows, cache_source)

                    self._current_event = generated_event
                    player_state.current_event_data = generated_event.model_dump()

                    if self.event_callback:
                        self.event_callback(generated_event, player_state)

                    logger.info(
                        f"★ Resume mode complete: Generated {len(generated_event.options)} options for existing story"
                    )
                    self._clear_generating_flag()
                    return generated_event

                except Exception as e:
                    logger.error("Options for existing story failed error_type=%s", type(e).__name__, exc_info=True)
                    self._clear_generating_flag()
                    if source is not None:
                        raise StoryGenerationFailure(
                            "Weekly choices unavailable",
                            failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
                        ) from e

        # The session-level durable operation owns normal request concurrency.
        # Keep this guard for direct callers, but never infer stale ownership
        # from elapsed wall time: a valid model call can exceed two minutes.
        with self._generation_guard:
            if self._generating:
                raise ValueError("Event generation in progress, please wait")
            # 设置生成标志（原子化，路由层另有 per-game 锁兜底）
            self._generating = True
            self._generating_start_time = time.time()

        # current_week and current_round already defined above in resume mode check
        # Re-fetch here to ensure consistency
        current_week = player_state.week
        current_round = player_state.current_round

        # ★ 显示用周数（人类可读，从1开始）
        week_display = (
            f"第{current_week + 1}周" if current_week is not None else "未知周"
        )
        logger.info(f"Generating round event: {week_display}, round={current_round}")

        # ★ 步骤0: 检查是否有预定事件需要触发
        scheduled_events = (
            player_state.get_pending_scheduled_events()
            if is_daily_timeline(player_state)
            else player_state.get_pending_scheduled_events(current_week, current_round)
        )
        if scheduled_events:
            logger.info(f"检测到 {len(scheduled_events)} 个预定事件需要触发")
            try:
                scheduled_event = self._generate_scheduled_event(
                    scheduled_events, player_state, stream_callback, status_callback
                )
                if scheduled_event:
                    scheduled_event = self._prepare_new_menu(scheduled_event, player_state)
                    self._current_event = scheduled_event
                    player_state.current_event_data = scheduled_event.model_dump()
                    # 标记预定事件已触发
                    for se in scheduled_events:
                        player_state.mark_scheduled_event_triggered(se.get("event_id"))
                    if self.event_callback:
                        self.event_callback(scheduled_event, player_state)
                    self._clear_generating_flag()
                    return scheduled_event
            except Exception:
                # This branch precedes the normal generation cleanup scope.
                # Always release the direct-call guard on terminal failure.
                self._clear_generating_flag()
                raise

        # Projected weekly fields stay frozen after migration. Daily prompts
        # already carry the accepted calendar history and yesterday's action.
        daily_mode = is_daily_timeline(player_state)
        round_context = "" if daily_mode else player_state.get_round_context()
        opening_day = (
            is_first_daily_day(player_state.timeline) if daily_mode
            else current_week == 0 and current_round == 0
        )
        use_daily_history = daily_mode and get_feature("daily_choice_payoff")
        opening_story = (getattr(player_state, "character_settings", {}) or {}).get(
            "opening_story"
        )
        if (
            opening_day
            and isinstance(opening_story, str)
            and opening_story.strip()
        ):
            round_context = (
                "【开场已呈现的经历 - 仅作连续性依据，不得复述其中的场景、对话或开场】\n"
                f"{opening_story.strip()}\n\n"
                f"{round_context}"
            ).strip()

        try:
            # 发送初始化状态
            if status_callback:
                status_callback("initializing")

            # 步骤1: 尝试生成新人物（存入待引入队列，不立即引入）
            # Share the round deadline. HTTP retries use the person's existing
            # correction allowance without consuming prose or validation calls.
            generation_tracker = self._round_tracker(
                daily=is_daily_timeline(player_state), state=player_state
            )
            with AuxiliaryBudget.optional(generation_tracker, RELATIONSHIP_PERSON_ATTEMPTS).active():
                self.character_introduction_service.maybe_generate_new_character(
                    probability=0.08
                )

            # 步骤2: 检查是否有合适的引入机会
            new_character = None
            pending_entry = (
                self.character_introduction_service.check_introduction_opportunity()
            )
            if pending_entry:
                new_character = (
                    self.character_introduction_service.introduce_pending_character(
                        pending_entry
                    )
                )
                if new_character:
                    logger.info("Introduced pending character")

            # 获取最新的状态（可能已包含新引入的人物）
            # P2-性能优化：生成 prompt 只需近期上下文，使用字段投影避免全量序列化。
            state_dict = self._prompt_context(player_state)
            character_settings = state_dict.get("character_settings", {})

            # Reviews keep their summaries, while story generation receives the
            # append-only event log as its cache-stable historical context.
            if status_callback:
                status_callback("loading_context")
            historical_weekly, historical_yearly = None, None

            # 检测关系事件触发
            relationship_events = []
            try:
                era_info = character_settings.get("era", {})
                era = era_info.get("era_description", "modern")
                relationship_events = self.relationship_service.get_triggered_events(
                    player_state, era=era, max_events=2
                )
                if relationship_events:
                    logger.info("Relationship events count=%d", len(relationship_events))
            except Exception as e:
                logger.warning("Relationship event detection failed error_type=%s", type(e).__name__)

            # 构建世界模型用于约束和校验
            if status_callback:
                status_callback("building_world")
            world_model = None
            try:
                if is_daily_timeline(player_state):
                    from src.game.world_constraint_freshness import (
                        author_context, build_validation_world_model,
                    )

                    validation_view = build_validation_world_model(player_state)
                    world_model = validation_view.world_model
                    resolved_prompt_context = author_context(world_model, hints=validation_view.soft_context)
                    if resolved_prompt_context:
                        round_context = (
                            f"{round_context}\n\n{resolved_prompt_context}"
                        ).strip()
                    if not validation_view.freshness.world_derivations_are_fresh:
                        self._log_stale_world_constraint_downgrade(
                            game_id=getattr(player_state, "game_id", None),
                            day_index=(getattr(player_state, "timeline", {}) or {}).get(
                                "day_index"
                            ),
                            categories=(
                                "location",
                                "commitment",
                                "causal",
                                "career",
                                "habit",
                            ),
                            reason=validation_view.freshness.reason,
                        )
                else:
                    from src.game.world_model import WorldModel

                    world_model = WorldModel.from_player_state(player_state)
                logger.info(
                    f"WorldModel built: {len(world_model.character_locations)} locations, "
                    f"{len(world_model.career_records)} careers, "
                    f"{len(world_model.active_commitments)} commitments, "
                    f"{len(world_model.causal_chains)} causal chains"
                )
            except Exception as e:
                logger.warning("World model unavailable error_type=%s", type(e).__name__)

            # 发送开始生成故事的状态
            if status_callback:
                status_callback("generating_story")

            foreshadowing_state = player_state
            if is_daily_timeline(player_state) and get_feature(
                "daily_world_projection_v1"
            ):
                foreshadowing_state = SimpleNamespace(
                    foreshadowing_seeds=getattr(
                        world_model,
                        "hard_foreshadowing_seeds",
                        [],
                    ),
                    week=narrative_week(player_state),
                    pending_storylines=player_state.pending_storylines,
                    foreshadowing_metrics=player_state.foreshadowing_metrics,
                )

            ai_event = cast(
                Optional[GameEvent],
                self.ai_generator.generate_round_event(
                    player_state=state_dict,
                    language=self.language,
                    round_number=current_round,
                    round_context=round_context,
                    character_settings=character_settings,
                    stream_callback=stream_callback,
                    relationship_events=relationship_events,
                    historical_weekly_summary=historical_weekly,
                    historical_yearly_summary=historical_yearly,
                    game_date_info=player_state.get_game_date_info(),
                    pending_storylines=player_state.pending_storylines,
                    established_facts=getattr(
                        world_model,
                        "hard_established_facts",
                        player_state.established_facts,
                    ),
                    last_event_concluded=True if use_daily_history else player_state.last_event_concluded,
                    last_round_full_story="" if use_daily_history else player_state.last_round_full_story,
                    activated_foreshadowing=NarrativeManager.select_foreshadowing_seed(
                        foreshadowing_state
                    ),
                    character_habits=getattr(
                        world_model,
                        "hard_character_habits",
                        player_state.character_habits,
                    ),
                    world_model=world_model,
                    new_character=new_character,
                    status_callback=status_callback,
                    operation_id=operation_id,
                    generation_tracker=generation_tracker,
                ),
            )
            self._persist_long_context_snapshots(player_state, state_dict)

            # 如果有关系事件被触发，标记为已触发
            if relationship_events and ai_event:
                for rel_event in relationship_events:
                    try:
                        self.relationship_service.mark_event_triggered(
                            player_state,
                            rel_event["character_name"],
                            rel_event["event_type"],
                        )
                        logger.info("Relationship event marked as triggered")
                    except Exception as e:
                        logger.warning("Relationship update failed error_type=%s", type(e).__name__)

            if not ai_event:
                raise StoryGenerationFailure("AI generator returned no round event")

            ai_event = self._prepare_new_menu(ai_event, player_state)

            self._current_event = ai_event

            # Save current event to player state for persistence
            player_state.current_event_data = ai_event.model_dump()

            if self.event_callback:
                self.event_callback(ai_event, player_state)

            logger.info(
                f"Successfully generated round event for 第{current_week + 1}周, round {current_round}"
            )
            self._clear_generating_flag()
            return ai_event

        except StoryGenerationFailure:
            self._clear_generating_flag()
            raise
        except Exception as e:
            logger.error("Round generation failed error_type=%s", type(e).__name__, exc_info=True)
            self._clear_generating_flag()
            raise StoryGenerationFailure(f"Round event generation failed: {e}") from e

    def _prepare_new_menu(self, event: GameEvent, state: Any, *, resume: bool = False) -> GameEvent:
        if is_daily_timeline(state):
            return apply_daily_event_metadata(event, state, language=self.language, resume=resume)

        # Only revision 1 accepts a weekly click without a source. A previous
        # menu may already have been shown even if its options are now missing.
        # Exact restores bypass generation. Verified repairs already carry a
        # bumped revision. Give other replacements a fresh, versioned identity.
        # Loading a damaged body can drop the hot event while leaving its
        # identity in the current slot. A genuine first menu has neither.
        saved = state.current_event_data
        replacing = self._current_event is not None or (isinstance(saved, dict) and bool(saved))
        if replacing and event.revision == 1:
            event = event.model_copy(update={"event_id": f"evt_{uuid.uuid4().hex}", "revision": 2})
            # Only the publisher knows that it just issued a new identity.
            # An unrelated same-text save cannot grant this permission.
            slot = f"{state.week}:{state.current_round}"
            versions = getattr(state, "scene_versions", None)
            if isinstance(saved, dict) and saved.get("options") == [] and versions and slot in versions:
                from src.game.story_scene_version import retain_weekly_art

                retain_weekly_art(versions, slot, saved, event.model_dump(), issued_menu=True)
        return event

    @staticmethod
    def _with_weekly_source(event: GameEvent, source: GameEvent) -> GameEvent:
        if event.event_description != source.event_description:
            raise StoryGenerationFailure("Weekly source changed")
        # A newly assembled menu can bind a different action to the same index.
        # Only an exact database restore may reuse the prior click revision.
        return GameEvent(
            event_id=source.event_id, revision=source.revision + 1, story_date=source.story_date,
            event_description=source.event_description, options=event.options,
            delivery_notice=source.delivery_notice or event.delivery_notice,
        )

    def _fill_unseen_controls(
        self, event: GameEvent, state: Any,
    ) -> Optional[StoryDeliveryNotice]:
        # Loading a malformed menu can also yield an empty in-memory event.
        # Only an explicitly empty saved menu identifies new, unseen choices.
        saved = state.current_event_data
        if (
            not isinstance(saved, dict)
            or saved.get("options") != []
            or saved.get("event_description") != event.event_description
            or event.delivery_notice is not None
            or not protect_narrative_candidates(getattr(state, "game_id", None))
            or len(event.options) != resolve_display_budget(self.language).option_count
        ):
            return None
        from src.ai.round_options import RoundOptionRecovery

        if not OptionGenerator._unusable_slots(event.options) and sum(o.likely_choice for o in event.options) <= 1:
            return None
        recovery = RoundOptionRecovery(event.event_description, self.language, None, [])
        event.options = OptionGenerator._prepare_display_options(
            event.options, self._prompt_context(state), language=self.language, recovery=recovery,
        )
        if not recovery.fallback_count:
            return None
        return StoryDeliveryNotice(
            summary="已保留正文并补齐选项" if self.language == "zh" else "Choices restored",
            reason=(
                "原有正文未改动，部分选项已在本地补齐。"
                if self.language == "zh"
                else "The original story is unchanged. Some choices were filled in locally."
            ),
            retryable=False,
            attempts_used=1,
        )

    def _generate_options_only_with_timeout(
        self,
        *,
        existing_story: str,
        player_state: Any,
        require_model: bool = False,
    ) -> GameEvent:
        """Bound resume-only option generation so recovery never strands the player."""

        def call_options_generator() -> GameEvent:
            return cast(
                GameEvent,
                self.ai_generator.generate_options_only(
                    story_description=existing_story,
                    player_state=self._prompt_context(player_state),
                    character_settings=player_state.character_settings,
                    language=self.language,
                    **({"allow_contextual_fallback": False} if require_model else {}),
                ),
            )

        executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="options-resume"
        )
        future = executor.submit(bind_delivery_worker(call_options_generator))
        try:
            result = future.result(timeout=self._OPTIONS_ONLY_TIMEOUT)
            note_existing(options_only=True)
            return result
        except FutureTimeoutError:
            note_existing(options_only=True, timed_out=True)
            future.cancel()
            if require_model:
                raise
            logger.warning(
                "Options-only generation timed out after %.1fs; using contextual fallback options",
                self._OPTIONS_ONLY_TIMEOUT,
            )
            fallback_options = OptionGenerator.build_contextual_fallback_options(
                story_description=existing_story,
                language=self.language,
            )
            return GameEvent(event_description=existing_story, options=fallback_options)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _existing_story_satisfies_quick_constraints(
        self,
        *,
        existing_story: str,
        player_state: dict[str, Any],
        character_settings: dict[str, Any],
        language: str,
        resume_source: str,
    ) -> bool:
        """Do not resume a persisted story that already violates hard story constraints."""
        if not existing_story:
            return True

        from src.ai.quick_validator import quick_validate_story

        available_people_names = [
            p.get("name", "")
            for p in _collect_available_people(character_settings)
            if p.get("name")
        ]
        quick_result = quick_validate_story(
            story_text=existing_story,
            character_settings=character_settings,
            available_people=available_people_names,
            language=language,
        )
        from src.ai.daily_opening import (
            split_daily_opening_issues,
            validate_daily_first_opening,
        )

        daily_issues = validate_daily_first_opening(
            existing_story,
            player_state,
            character_settings,
            language,
        )
        daily_hard, daily_warnings = split_daily_opening_issues(daily_issues)
        quick_result.issues.extend(daily_hard)
        quick_result.warnings.extend(daily_warnings)
        if daily_hard:
            quick_result.passed = False
        observe_story(
            existing_story, entry="resume", phase="quick", language=language,
            old_action="accept" if quick_result.passed else "reject",
            owner=self.ai_generator, state=player_state, settings=character_settings,
        )
        if quick_result.passed:
            if quick_result.warnings:
                logger.info("Resume warnings count=%d", len(quick_result.warnings))
            return True

        logger.warning("Resume rejected count=%d", len(quick_result.issues))
        return False

    def _generate_fallback_event(self, is_round: bool = True) -> GameEvent:
        """Generate a fallback event when AI generation fails."""
        from src.ai.models import EventOption

        player_state = self.player_state
        language = self.language
        character_settings = getattr(player_state, "character_settings", {}) or {}
        player_dict = self._prompt_context(player_state)
        protagonist_name = (
            resolve_protagonist_name(player_dict, character_settings, None)
            or getattr(player_state, "player_name", "")
            or ("你" if language == "zh" else "You")
        )
        key_people = extract_required_key_people(character_settings)
        anchor_person = key_people[0] if key_people else {}
        occupation = self._extract_setting_text(
            character_settings,
            ["occupation", "job_title", "career", "profession", "identity"],
        )
        era = self._extract_setting_text(
            character_settings,
            ["era_description", "era_name", "world_context", "period", "year"],
        )
        role = anchor_person.get("role") or anchor_person.get("relationship") or ""

        if language == "zh":
            if anchor_person.get("name") or occupation or era:
                era_clause = f"在{era}的背景下，" if era else ""
                occupation_clause = f"作为{occupation}，" if occupation else ""
                anchor_clause = ""
                if anchor_person.get("name"):
                    role_clause = f"这位{role}" if role else "这位预设关键人物"
                    anchor_clause = (
                        f"{anchor_person['name']}{role_clause}仍在{protagonist_name}的关系网里，"
                        "提醒她先守住已确定的人物关系和现实处境。"
                    )
                description = (
                    f"{era_clause}第{getattr(player_state, 'week', 0) + 1}周，"
                    f"{protagonist_name}没有被新的陌生人物带离主线。"
                    f"{occupation_clause}她把眼前的线索和上一轮选择重新整理，"
                    f"{anchor_clause}"
                    "这一次保底事件只推进一个小决策：是先稳住当前关系，"
                    "还是把精力投入到下一步行动准备中。"
                )
            else:
                description = "一个平静的日子，没有特别的事情发生。"
            options = [
                EventOption(text="安静地度过", effects={}),
                EventOption(text="主动寻找有趣的事", effects={"mood": 5}),
                EventOption(text="专注于工作/学习", effects={"knowledge": 5}),
            ]
            if anchor_person.get("name"):
                options = [
                    EventOption(
                        text=f"联系{anchor_person['name']}确认下一步",
                        effects={
                            "knowledge": 3,
                            "relationships": {anchor_person["name"]: 2},
                        },
                    ),
                    EventOption(
                        text="先独自整理当前线索",
                        effects={"energy": -3, "knowledge": 2},
                    ),
                    EventOption(
                        text="放慢节奏恢复状态", effects={"mood": 3, "energy": 2}
                    ),
                ]
        else:
            if anchor_person.get("name") or occupation or era:
                era_clause = f"In the context of {era}, " if era else ""
                occupation_clause = f"as {occupation}, " if occupation else ""
                anchor_clause = ""
                if anchor_person.get("name"):
                    role_clause = f" as {role}" if role else ""
                    anchor_clause = (
                        f"{anchor_person['name']}{role_clause} remains part of "
                        f"{protagonist_name}'s preset relationship network. "
                    )
                description = (
                    f"{era_clause}week {getattr(player_state, 'week', 0) + 1} gives "
                    f"{protagonist_name} a quieter fallback moment. {occupation_clause}"
                    f"{anchor_clause}The scene stays inside the established character setup "
                    "and asks only one small decision: preserve the current relationship thread "
                    "or prepare the next concrete action."
                )
            else:
                description = "A quiet day with nothing special happening."
            options = [
                EventOption(text="Spend quietly", effects={}),
                EventOption(text="Look for something interesting", effects={"mood": 5}),
                EventOption(text="Focus on work/study", effects={"knowledge": 5}),
            ]
            if anchor_person.get("name"):
                options = [
                    EventOption(
                        text=f"Check in with {anchor_person['name']}",
                        effects={
                            "knowledge": 3,
                            "relationships": {anchor_person["name"]: 2},
                        },
                    ),
                    EventOption(
                        text="Organize the current clues",
                        effects={"energy": -3, "knowledge": 2},
                    ),
                    EventOption(
                        text="Slow down and recover", effects={"mood": 3, "energy": 2}
                    ),
                ]

        return GameEvent(
            event_description=description,
            options=options,
        )

    @staticmethod
    def _extract_setting_text(
        character_settings: dict[str, Any], keys: list[str]
    ) -> str:
        """Extract a concise setting value from nested character settings."""
        if not character_settings:
            return ""

        def walk(value: Any) -> str:
            if isinstance(value, dict):
                for key in keys:
                    item = value.get(key)
                    if item is not None and str(item).strip():
                        return str(item).strip()
                for item in value.values():
                    found = walk(item)
                    if found:
                        return found
            elif isinstance(value, list):
                for item in value:
                    found = walk(item)
                    if found:
                        return found
            elif value is not None and str(value).strip():
                return str(value).strip()
            return ""

        return walk(character_settings)

    @model_phase("prose")
    def _generate_scheduled_event(
        self,
        scheduled_events: list[Dict[str, Any]],
        player_state: Any,
        stream_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[Any], None]] = None,
    ) -> Optional[GameEvent]:
        """根据预定事件生成强制事件。

        当检测到有预定事件需要触发时，调用此方法生成事件。
        事件内容必须围绕兑现承诺展开。

        Args:
            scheduled_events: 预定事件列表
            player_state: PlayerState 实例
            stream_callback: 流式回调
            status_callback: 状态回调

        Returns:
            GameEvent 实例
        """
        if status_callback:
            status_callback("generating_scheduled_event")

        daily_mode = is_daily_timeline(player_state)
        scheduled_attempt()
        attempts_used = 0

        # 合并多个预定事件的信息（如果有多个）
        all_parties: set[str] = set()
        event_hints = []
        max_importance = "normal"
        from src.game.constants import IMPORTANCE_ORDER

        for se in scheduled_events:
            parties = se.get("parties")
            if isinstance(parties, list):
                all_parties.update(item for item in parties if isinstance(item, str))
            if se.get("event_hint"):
                event_hints.append(str(se.get("event_hint")))
            # 取最高重要程度
            se_importance = se.get("importance", "normal")
            if IMPORTANCE_ORDER.get(se_importance, 2) < IMPORTANCE_ORDER.get(
                max_importance, 2
            ):
                max_importance = se_importance

        logger.info("Generating scheduled event commitments=%d", len(scheduled_events))

        try:
            # 使用AI生成事件内容，但必须包含承诺的核心元素
            # P2-性能优化：投影近期上下文即可；duck-typed 状态回退到全量序列化。
            state_dict = self._prompt_context(player_state)
            character_settings = state_dict.get("character_settings", {})

            # 构建强制事件提示词
            prompt = self._build_scheduled_event_prompt(
                scheduled_events=scheduled_events,
                player_state=state_dict,
                character_settings=character_settings,
                language=self.language,
            )

            from src.ai.system_prompts import get_system_prompt

            sys_prompt = get_system_prompt("scheduled_event", self.language)

            from src.ai.quick_validator import quick_validate_story, render_quick_retry_issue

            available_people_names = [
                p.get("name", "")
                for p in _collect_available_people(character_settings)
                if p.get("name")
            ]
            last_validation_error = ""
            last_rejected_story = ""
            format_retry = False
            last_validation_findings: list[ValidationFinding] = []
            generation_tracker = self._round_tracker(state=player_state)
            execution_budget = generation_tracker.budget
            quality_level = execution_budget.quality_level
            narrative_budget = (
                execution_budget
                if daily_mode or get_feature("unified_narrative_budgets")
                else None
            )
            max_attempts = (
                narrative_budget.prose_call_limit if narrative_budget is not None else 2
            )

            for attempt in range(max_attempts):
                attempts_used = attempt + 1
                prompt_for_attempt = prompt
                if attempt > 0 and last_validation_error:
                    if self.language == "zh":
                        prompt_for_attempt += (
                            "\n\n【快速一致性修正 - 必须重写】\n"
                            f"{last_validation_error}\n"
                            f"【上一稿全文】\n{last_rejected_story}\n【上一稿结束】\n"
                            "请重新生成这个预定事件，严格使用可用人物列表、预设关键人物和既有人设。"
                        )
                    else:
                        prompt_for_attempt += (
                            "\n\n[Quick Consistency Fix - Regenerate Required]\n"
                            f"{last_validation_error}\n"
                            f"[Previous draft]\n{last_rejected_story}\n[End draft]\n"
                            "Regenerate this scheduled event using the available people, preset cast, and existing setting."
                        )
                if format_retry:
                    prompt_for_attempt += (
                        "\n\n【格式修正】请返回一个完整的 JSON 对象。event_description 必须是非空的正文字符串，"
                        "options 必须是三个选项的数组。不要单独输出正文或 Markdown。"
                        if self.language == "zh"
                        else "\n\n[Format correction] Return one complete JSON object. "
                        "Use a nonempty story string for event_description and an array of three "
                        "choices for options. No bare prose or Markdown."
                    )
                if attempt and status_callback:
                    # A transport recovery can spend the last prose call
                    # without starting a new draft. Check before resetting
                    # subscribers, but don't charge a failed callback.
                    generation_tracker.assert_available("prose")
                    status_callback(
                        {
                            "phase": "retry",
                            "attempt": attempt + 1,
                            "max_attempts": max_attempts,
                            "quality_level": quality_level,
                        }
                    )

                generation_tracker.consume("prose")
                scheduled_attempt(attempt)
                response = self.ai_generator.ai_client.call(
                    language=self.language,
                    system_prompt=sys_prompt,
                    user_prompt=prompt_for_attempt,
                    temperature=0.85 if attempt == 0 else 0.65,
                    max_tokens=(
                        narrative_budget.max_output_tokens
                        if narrative_budget is not None
                        else get_generation_budget(quality_level).max_tokens
                    ),
                    response_format={"type": "json_object"},
                    # The provider emits a JSON event, never display its raw chunks.
                    stream_callback=None,
                    thinking=False,
                    request_timeout=generation_tracker.cap_timeout(),
                    generation_tracker=generation_tracker,
                )

                data = _parse_scheduled_response(response)

                if data is not None:
                    raw_body = data.get("event_description")
                    event_desc = narrative_body(raw_body).strip()
                    if not event_desc or event_desc != raw_body:
                        observe_story(
                            raw_body if isinstance(raw_body, str) else "", entry="scheduled",
                            phase="normalize", old_action="normalize" if event_desc else "reject",
                            language=self.language, owner=self.ai_generator, state=state_dict,
                            settings=character_settings, budget=narrative_budget,
                        )
                    if narrative_budget is not None:
                        correction = length_correction(event_desc, narrative_budget)
                        if correction:
                            observe_story(
                                event_desc, entry="scheduled", phase="length", old_action="reject",
                                language=self.language, owner=self.ai_generator, state=state_dict,
                                settings=character_settings, budget=narrative_budget,
                            )
                            scheduled_result(overlength=True)
                            last_validation_error = correction
                            last_rejected_story = event_desc
                            last_validation_findings = []
                            continue

                    if event_desc and repeats_daily_story(event_desc, state_dict):
                        last_validation_error = (
                            "正文与已保存的故事重复，请从当前日期推进新事件。"
                            if self.language == "zh"
                            else "The story duplicates a saved scene. Advance today's events."
                        )
                        last_validation_findings = findings_from_legacy(
                            issues=[last_validation_error], warnings=[], source="repetition"
                        )
                        last_rejected_story = event_desc
                        continue

                    options_data = data.get("options", [])
                    options = OptionGenerator._parse_candidate_options(
                        options_data, daily_mode=daily_mode
                    )

                    if event_desc:
                        if daily_mode:
                            from src.ai.round_options import RoundOptionRecovery, validation_people_names

                            # The scheduled prompt lists the authored cast, not
                            # all relationship cards or every party in a note.
                            menu = RoundOptionRecovery(
                                event_desc, self.language, character_settings,
                                validation_people_names(state_dict, character_settings),
                            )
                            options = menu.prepare_daily_options(
                                options, state_dict, screen_all=False, roster_only=bool(available_people_names),
                            )
                        options = OptionGenerator.complete_new_event_options(
                            options,
                            story_description=event_desc,
                            language=self.language,
                            decision_history=recent_decisions(state_dict),
                            player_state=state_dict,
                        )
                        from src.game.daily_transition import (
                            prepare_daily_option_transitions,
                        )

                        options = prepare_daily_option_transitions(
                            options,
                            state_dict,
                            language=self.language,
                        )
                        quick_result = quick_validate_story(
                            story_text=event_desc,
                            character_settings=character_settings,
                            available_people=available_people_names,
                            required_people=sorted(all_parties),
                            language=self.language,
                        )
                        from src.ai.daily_opening import (
                            split_daily_opening_issues,
                            validate_daily_first_opening,
                        )

                        daily_issues = validate_daily_first_opening(
                            event_desc,
                            state_dict,
                            character_settings,
                            self.language,
                        )
                        daily_hard, daily_warnings = split_daily_opening_issues(
                            daily_issues
                        )
                        quick_result.issues.extend(daily_hard)
                        quick_result.warnings.extend(daily_warnings)
                        if daily_hard:
                            quick_result.passed = False
                        observe_story(
                            event_desc, entry="scheduled", phase="quick", language=self.language,
                            old_action="accept" if quick_result.passed else "reject", owner=self.ai_generator,
                            state=state_dict, settings=character_settings, budget=narrative_budget,
                            required_people=all_parties,
                        )
                        if not quick_result.passed:
                            last_validation_error = "; ".join(
                                render_quick_retry_issue(issue, daily=daily_mode)
                                for issue in quick_result.issues
                            )
                            last_rejected_story = event_desc
                            last_validation_findings = list(quick_result.hard_findings)
                            logger.warning(
                                "Scheduled event quick validation failed count=%d", len(quick_result.issues)
                            )
                            continue

                        event = GameEvent(
                            event_description=event_desc,
                            options=options,
                        )
                        if stream_callback:
                            stream_callback(event_desc)
                        scheduled_result()
                        logger.info("Scheduled event generated length=%d", len(event_desc))
                        return event

                # A malformed envelope has no attributable draft to validate or echo.
                # Spend at most one of the existing attempts correcting the format.
                if format_retry or attempts_used == max_attempts:
                    if daily_mode:
                        raise StoryGenerationFailure(
                            "invalid scheduled event response structure",
                            failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
                            attempts_used=attempts_used,
                        )
                    break
                format_retry = True

            if daily_mode:
                raise StoryGenerationFailure(
                    "scheduled event candidates exhausted required validation",
                    findings=last_validation_findings,
                    attempts_used=attempts_used,
                )

            # Legacy weekly rounds keep their deterministic compatibility fallback.
            logger.warning("解析预定事件响应失败，使用简化版本")
            return self._generate_simple_scheduled_event(scheduled_events, player_state)

        except StoryGenerationFailure:
            raise
        except Exception as e:
            logger.error("Scheduled event failed error_type=%s", type(e).__name__)
            if daily_mode:
                raise StoryGenerationFailure(
                    f"scheduled event generation failed: {type(e).__name__}",
                    attempts_used=attempts_used,
                ) from e
            return self._generate_simple_scheduled_event(scheduled_events, player_state)

    def _build_scheduled_event_prompt(
        self,
        scheduled_events: list[Dict[str, Any]],
        player_state: Dict[str, Any],
        character_settings: Dict[str, Any],
        language: str,
    ) -> str:
        """构建预定事件的提示词。"""

        timeline = player_state.get("timeline")
        daily_mode = isinstance(timeline, dict) and timeline.get("version") == 2
        progress = daily_mode and get_feature("daily_choice_payoff")
        zh = language == "zh"

        # Keep each party tied to their commitment. An event hint can predict an unconfirmed outcome.
        descriptions = []
        all_parties: set[str] = set()
        event_hints = []

        for se in scheduled_events:
            description = se.get("description", "")
            parties = se.get("parties")
            if isinstance(parties, list):
                names = [item for item in parties if isinstance(item, str)]
                if progress and names:
                    description += f"（{'、'.join(names)}）" if zh else f" ({', '.join(names)})"
                else:
                    all_parties.update(names)
            descriptions.append(description)
            if not progress and se.get("event_hint"):
                event_hints.append(str(se.get("event_hint")))

        combined_description = ("\n" if progress else "；").join(descriptions)
        combined_hint = "；".join(event_hints) if event_hints else ""
        parties_str = "、".join(all_parties) if all_parties else ""

        player_name = (
            resolve_protagonist_name(player_state, character_settings, None) or "主角"
        )
        protagonist_gender = _extract_gender_text(character_settings)
        character_context, available_people = _build_full_character_context(
            character_settings,
            language,
        )
        available_people_str = _build_available_people_constraint(
            available_people, language
        )
        name_instruction = _build_protagonist_identity_instruction(
            player_name,
            protagonist_gender,
            language,
        )
        required_cast_context = build_required_cast_constraints(
            character_settings or {}, language
        )
        modern_world_boundary = build_realistic_modern_world_boundary(
            character_settings,
            language,
        )
        era_constraints = _build_era_anachronism_constraints(
            character_settings, language
        )
        week = int(player_state.get("week", 0) or 0)
        current_round = int(player_state.get("current_round", 0) or 0)
        rounds_per_week = player_state.get("rounds_per_week", 3) or 3
        total_chapter = week * int(rounds_per_week) + current_round + 1

        zh_chapter_constraint = (
            _build_zh_chapter_constraint(
                total_chapter,
                week,
                current_round,
                character_settings,
            )
            if language == "zh" and not daily_mode
            else ""
        )
        current_facts = build_current_story_facts(player_state, language, include_date=False)
        resolved_hard_context = ""
        resolved_writing_context = ""
        if daily_mode:
            from src.ai.story_generator import StoryGenerator

            resolved_world = StoryGenerator._build_world_model_from_state_dict(
                player_state
            )
            if resolved_world is not None:
                hard_sections = [resolved_world.build_constraints_text(language)]
                hard_facts = getattr(
                    resolved_world,
                    "hard_established_facts",
                    (),
                )
                fact_lines = [
                    str(fact.get("fact") or "").strip()
                    for fact in hard_facts
                    if isinstance(fact, dict) and str(fact.get("fact") or "").strip()
                ]
                if fact_lines:
                    label = (
                        "【不可变基础事实】"
                        if language == "zh"
                        else "[Immutable Base Facts]"
                    )
                    hard_sections.append(label + "\n" + "\n".join(fact_lines))
                resolved_hard_context = "\n".join(
                    section for section in hard_sections if section
                )
                from src.game.world_constraint_freshness import author_context

                writing_context = author_context(resolved_world)
                if writing_context:
                    label = (
                        "【连续性写作上下文（软记录不得作为拒稿依据）】"
                        if language == "zh"
                        else "[Continuity Writing Context (soft records are not rejection grounds)]"
                    )
                    resolved_writing_context = label + "\n" + writing_context
        daily_constraint = build_daily_story_mode_constraint(
            player_state, character_settings, language, history_context=resolved_writing_context
        )
        if progress:
            daily_constraint = active_thread_source(
                player_state, language, already_shown=resolved_writing_context + daily_constraint,
            ) + daily_constraint
        raw_quality = getattr(self.ai_generator, "quality_level", None) or "expert"
        quality_level = str(getattr(raw_quality, "value", raw_quality))
        length_requirement = resolve_prompt_length_requirement(
            NarrativeKind.ROUND, quality_level, language, daily=daily_mode, daily_state=player_state
        )
        option_length_requirement = resolve_option_length_requirement(language)
        example_options: list[dict[str, Any]] = []
        for index, effect in enumerate(("energy", "mood", "knowledge"), 1):
            option: dict[str, Any] = {
                "text": f"回应承诺的具体行动{index}" if zh else f"Specific action {index}",
                "effects": {effect: -3 if index == 1 else 2},
            }
            if progress:
                # The daily parser discards generated transitions and assigns them locally.
                option["likely_choice"] = index == 1
            elif daily_mode:
                option["transition_text"] = (
                    "承接这一行动的次日转场句" if zh else "A transition to the next day."
                )
            example_options.append(option)
        example = json.dumps(
            {
                "event_description": "完整故事正文" if zh else "Complete story prose",
                "options": example_options,
            },
            ensure_ascii=False,
        )

        if language == "zh":
            current_time = (
                "" if daily_mode else f"当前时间：{_zh_timeline_title(week, current_round)}"
            )
            if progress:
                premise = f"【今日到期】\n{combined_description}"
                scene_rules = (
                    "1. 写清每项约定今日的进展和已有选择的后果。受阻或改期要有缘由和代价，"
                    "别只留线索，不提前兑现尚未到期的事。\n"
                    "2. 逐名提及当事人。名单外姓名仅见于原约定，不让其出场或代答。"
                )
                choice_rules = (
                    "6. 把下一项决定留给玩家。按主角所知给出代价各异的下一步，不重选或预言结果。\n"
                    "7. 仅最符合主角一贯取舍的一项 likely_choice 为 true。"
                    + next_day_actions(language)
                )
            else:
                premise = f"""【强制事件】角色之前做出的承诺必须在本轮兑现。

承诺内容：{combined_description}
涉及人物：{parties_str}
事件提示：{combined_hint}"""
                scene_rules = "1. 事件必须围绕兑现上述承诺展开\n2. 必须涉及上述人物"
                choice_rules = "6. 选项应呈现真实的权衡取舍"
                if daily_mode:
                    choice_rules += (
                        "\n7. 每个选项必须包含 transition_text：一句12-28个汉字的含蓄次日转场，"
                        "不得复述选项、显示数值、预言结果或引入新事实"
                    )
            return f"""{premise}

{current_time}
玩家姓名：{player_name}
{current_facts}

{zh_chapter_constraint}
{daily_constraint}

【角色设定硬约束】
{character_context if character_context else "标准现代青年"}{name_instruction}{available_people_str}
{required_cast_context}{modern_world_boundary}{era_constraints}
{resolved_hard_context}

{resolved_writing_context}

【要求】
{scene_rules}
3. 用第三人称旁白自然衔接之前的承诺，允许对白和书信使用人物自己的口吻
4. 仅正文计入篇幅。{length_requirement}
5. 提供恰好3个选项，每个选项{option_length_requirement}、过长必须重写，且都要与承诺相关
{choice_rules}

【输出格式】
按以下结构填写故事、选项及实际属性变化，不照抄示例值。
{example}

只返回JSON，不要其他文本。"""
        else:
            current_time = (
                "" if daily_mode else f"Current time: Week {week + 1}, {_round_name(current_round, 'en')}"
            )
            if progress:
                premise = f"[Due today]\n{combined_description}"
                scene_rules = (
                    "1. Show concrete progress on each due commitment and the effects of any chosen action. "
                    "If blocked or postponed, show why and at what cost. "
                    "No mere hints or early fulfillment of future commitments.\n"
                    "2. Name each party. Names outside the cast belong only in the agreement. Give them no actions or dialogue."
                )
                choice_rules = (
                    "6. Leave the next decision to the player. Use what the protagonist knows. "
                    "Offer distinct next steps and costs without repeats or predictions.\n"
                    "7. Set likely_choice to true only for the most in-character option. "
                    + next_day_actions(language)
                )
            else:
                premise = f"""[MANDATORY EVENT] The character must fulfill their previous commitment this round.

Commitment: {combined_description}
Characters involved: {parties_str}
Event hints: {combined_hint}"""
                scene_rules = (
                    "1. The event must center on fulfilling the above commitment\n"
                    "2. Must involve the listed characters"
                )
                choice_rules = "6. Options should present real trade-offs"
                if daily_mode:
                    choice_rules += (
                        "\n7. Every option must include transition_text: one subtle 5-18 word sentence of at most 80 characters "
                        "carrying the choice toward tomorrow without stats, predictions, or new facts"
                    )
            return f"""{premise}

{current_time}
Player name: {player_name}
{current_facts}

{daily_constraint}

[Character Setting Hard Constraints]
{character_context if character_context else "Standard modern young adult"}{name_instruction}{available_people_str}
{required_cast_context}{modern_world_boundary}{era_constraints}
{resolved_hard_context}

{resolved_writing_context}

[Requirements]
{scene_rules}
3. Refer naturally to the promise in third-person narration. Quoted dialogue and letters may use the speaker's own voice.
4. Count only the story prose. {length_requirement}
5. Provide exactly 3 options, each targeting {option_length_requirement}; rewrite any option over 16 words, and keep each related to the commitment
{choice_rules}

[Output Format]
Use this structure with your own prose, choices and effects. Replace the sample values.
{example}

Return ONLY JSON, no other text."""

    def _generate_simple_scheduled_event(
        self,
        scheduled_events: list[Dict[str, Any]],
        player_state: Any,
    ) -> GameEvent:
        """生成一个简单的预定事件（当AI生成失败时的后备方案）。"""
        # 合并描述
        descriptions = [se.get("description", "") for se in scheduled_events]
        combined_desc = "；".join(descriptions)

        language = self.language
        state_dict = (
            self._prompt_context(player_state) if player_state is not None else {}
        )
        timeline = state_dict.get("timeline")
        first_daily_day = (
            isinstance(timeline, dict) and int(timeline.get("day_index") or 0) == 0
        )

        if language == "zh":
            if first_daily_day:
                from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

                character_settings = state_dict.get("character_settings", {}) or {}
                protagonist = (
                    resolve_protagonist_name(state_dict, character_settings, None)
                    or "主角"
                )
                raw_vision = str(
                    state_dict.get("life_vision")
                    or character_settings.get("life_vision")
                    or "尚待实现的人生方向"
                )
                safe_vision = sanitize_persisted_life_vision(raw_vision)
                vision = " ".join(safe_vision.split())
                vision = vision.translate(str.maketrans("。！？.!?", "，，，，，，"))
                vision = vision.strip("，, ")
                event_desc = (
                    f"{protagonist}仍把“{vision}”放在心上，却先要面对眼前这份必须兑现的承诺。\n\n"
                    f"清晨，{protagonist}站在约定的地点，关于{combined_desc}的现实问题已经摆到面前。"
                )
            else:
                event_desc = f"到了兑现承诺的时候了。{combined_desc}。你需要做出选择。"
            options = [
                EventOption(text="认真兑现承诺", effects={"mood": 10, "energy": -10}),
                EventOption(text="敷衍了事", effects={"mood": -5}),
                EventOption(text="找借口推迟", effects={"mood": -15}),
            ]
        else:
            if first_daily_day:
                from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

                character_settings = state_dict.get("character_settings", {}) or {}
                protagonist = (
                    resolve_protagonist_name(state_dict, character_settings, None)
                    or "The protagonist"
                )
                raw_vision = str(
                    state_dict.get("life_vision")
                    or character_settings.get("life_vision")
                    or "an unrealized direction"
                )
                safe_vision = sanitize_persisted_life_vision(raw_vision)
                vision = " ".join(safe_vision.split())
                vision = vision.translate(str.maketrans("。！？.!?", ",,,,,,"))
                vision = vision.strip("，, ")
                event_desc = (
                    f'{protagonist} still holds onto "{vision}", yet must first face the commitment waiting in reality.\n\n'
                    f"That morning, {protagonist} stands at the agreed place as {combined_desc} comes due."
                )
            else:
                event_desc = f"It's time to fulfill your commitment. {combined_desc}. You need to make a choice."
            options = [
                EventOption(
                    text="Fulfill the commitment seriously",
                    effects={"mood": 10, "energy": -10},
                ),
                EventOption(text="Do it half-heartedly", effects={"mood": -5}),
                EventOption(text="Make an excuse to delay", effects={"mood": -15}),
            ]

        event = GameEvent(
            event_description=event_desc,
            options=options,
        )
        from src.game.daily_transition import prepare_daily_option_transitions

        event.options = prepare_daily_option_transitions(
            event.options,
            state_dict,
            language=language,
        )
        scheduled_result(template=True)
        return event
