"""AI event generator - Facade pattern.

This module was refactored from a 1174-line God Class into a lightweight
facade that delegates to focused sub-services:
  - StoryGenerator:   story text generation (two-stage pipeline Step 1)
  - OptionGenerator:  option generation + validation (Step 2)
  - SummaryGenerator: compression, weekly/monthly/yearly summaries
  - StoryRewriter:    segment rewriting + full regeneration

All existing public method signatures are preserved for backward compatibility.
"""

import json
import logging
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from config.settings import PRESETS_DIR, settings
from src.ai.budgets import (
    GenerationCallTracker,
    GenerationOperation,
    NarrativeKind,
    resolve_narrative_budget,
    round_provider_budget,
)
from src.ai.cache import EventCache
from src.ai.client import AIClient
from src.ai.models import GameEvent
from src.ai.option_generator import OptionGenerator
from src.ai.provider_attempts import ProviderAttempts
from src.ai.story_generator import StoryGenerator
from src.ai.story_rewriter import RevisionTracker, StoryRewriter
from src.ai.summary_generator import SummaryGenerator
from src.observability.request_context import (
    RequestContext,
    current_request_context,
    request_context,
    resolve_operation_id,
    resolve_request_id,
)
from src.observability.story_policy_shadow import observe_story

logger = logging.getLogger(__name__)


class EventGenerator:
    """Facade - delegates to focused sub-services.

    Preserves backward compatibility for all existing callers.
    All AI calls go through ``self.ai_client`` (AIClient).
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        use_cache: bool = True,
        quality_level=None,
    ):
        """
        Initialize the event generator.

        Args:
            api_key: OpenAI API key (defaults to settings)
            model: OpenAI model name (defaults to settings)
            use_cache: Whether to use event cache
            quality_level: Story generation quality level (fast/expert/master)
        """
        # Core AI client (new abstraction)
        self.ai_client = AIClient(api_key, model)

        # Cache
        self.use_cache = use_cache and settings.CACHE_EVENTS
        self.cache = EventCache() if self.use_cache else None

        # Preset events
        self.preset_events = self._load_preset_events()

        # Sub-services
        self.story_gen = StoryGenerator(self.ai_client, quality_level=quality_level)
        self.option_gen = OptionGenerator(self.ai_client)
        self.summary_gen = SummaryGenerator(self.ai_client)
        self.quality_level = self.story_gen.quality_level.value
        self.rewriter = StoryRewriter(
            self.ai_client,
            quality_level=self.quality_level,
        )

    # ==================== Backward-Compatible AI Calling ====================

    def _call_ai(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        thinking: Optional[bool] = None,
    ) -> str:
        """Backward-compatible private AI call (delegates to AIClient)."""
        return self.ai_client.call(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            stream_callback=stream_callback,
            model=model,
            thinking=thinking,
        )

    def generate_completion(
        self,
        prompt: str,
        system_prompt: str = "You are a helpful assistant.",
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        retry_count: int = 1,
        language: str = "zh",
        request_timeout: Optional[float] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        request_deadline: Optional[float] = None,
        *,
        provider_attempts: Optional[ProviderAttempts] = None,
    ) -> str:
        """Public AI text generation interface.

        Args:
            prompt: User prompt text
            system_prompt: System prompt text
            temperature: Generation temperature
            max_tokens: Maximum tokens
            stream_callback: Optional streaming callback
            model: Optional model override
            retry_count: Number of attempts (1 = no retry, 2+ = retry with error feedback)
            language: Language for error feedback and truncation recovery
            thinking: Disable thinking for DeepSeek V4 when False
            provider_attempts: An outer correction loop may own the physical call limit.
        """
        if retry_count > 1:
            if provider_attempts is not None:
                raise ValueError("Only one retry policy may own provider attempts")
            return self.ai_client.call_with_retry(
                system_prompt=system_prompt,
                user_prompt=prompt,
                retry_count=retry_count,
                temperature=temperature,
                max_tokens=max_tokens,
                stream_callback=stream_callback,
                model=model,
                language=language,
                request_timeout=request_timeout,
                request_deadline=request_deadline,
                thinking=thinking,
                generation_tracker=generation_tracker,
            )
        if generation_tracker is not None:
            generation_tracker.consume("prose")
        options: Dict[str, Any] = {}
        if provider_attempts is not None:
            options["_attempts"] = provider_attempts
        return self.ai_client.call(
            language=language,
            system_prompt=system_prompt,
            user_prompt=prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            stream_callback=stream_callback,
            model=model,
            request_timeout=request_timeout,
            request_deadline=request_deadline,
            thinking=thinking,
            generation_tracker=generation_tracker,
            **options,
        )

    def generate_completion_json(
        self,
        prompt: str,
        system_prompt: str = "You are a helpful assistant. Return valid JSON.",
        temperature: float = 0.8,
        max_tokens: int = 2000,
        model: Optional[str] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        allow_truncation_recovery: bool = True,
        request_timeout: Optional[float] = None,
        request_deadline: Optional[float] = None,
        language: str = "zh",
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Public AI JSON generation interface."""
        if generation_tracker is not None:
            generation_tracker.consume("prose")
        return self.ai_client.call_json(
            system_prompt=system_prompt,
            user_prompt=prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            model=model,
            thinking=thinking,
            generation_tracker=generation_tracker,
            allow_truncation_recovery=allow_truncation_recovery,
            response_format=response_format,
            language=language,
            request_timeout=request_timeout,
            request_deadline=request_deadline,
        )

    def generate_stream(
        self,
        prompt: str,
        system_prompt: str = "You are a helpful assistant.",
        temperature: float = 0.8,
        max_tokens: int = 2000,
        model: Optional[str] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        request_timeout: Optional[float] = None,
    ):
        """Public AI streaming interface - returns raw stream object.

        Use this when you need direct access to the stream object
        (e.g., for UI streaming display).

        Returns:
            OpenAI stream object that yields chunks
        """
        if generation_tracker is not None:
            generation_tracker.consume("prose")
        return self.ai_client.stream(
            system_prompt=system_prompt,
            user_prompt=prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            model=model,
            thinking=thinking,
            generation_tracker=generation_tracker,
            request_timeout=request_timeout,
        )

    # ==================== Preset Events ====================

    def _load_preset_events(self) -> Dict[str, Any]:
        """Load preset events from JSON file."""
        preset_file = PRESETS_DIR / "events.json"
        if preset_file.exists():
            try:
                with open(preset_file, "r", encoding="utf-8") as f:
                    return json.load(f)  # type: ignore[no-any-return]
            except Exception as e:
                logger.warning(f"Failed to load preset events: {e}")
        return {}

    def _get_preset_milestone_event(
        self, week: int, language: str, player_state: Optional[Dict[str, Any]] = None,
    ) -> Optional[GameEvent]:
        """Get preset milestone event if available."""
        if not self.preset_events:
            return None

        milestone_events = self.preset_events.get("milestone_events", [])
        for event_data in milestone_events:
            if event_data.get("week") == week:
                lang_data = event_data.get(language)
                if lang_data:
                    try:
                        event = GameEvent(**lang_data)
                        options = OptionGenerator.complete_new_event_options(
                            event.options,
                            story_description=event.event_description,
                            language=language,
                            player_state=player_state,
                        )
                        return event.model_copy(update={"options": options})
                    except Exception as e:
                        logger.warning(f"Failed to parse preset milestone event: {e}")
        return None

    # ==================== Delegated Methods ====================

    def generate_event(
        self,
        player_state: Dict[str, Any],
        language: str = "en",
        retry_count: int = 3,
        week: Optional[int] = None,
        character_settings: Optional[Dict[str, Any]] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
        force: bool = False,
        four_week_summary: Optional[str] = None,
        yearly_summary: Optional[str] = None,
        opening_story: Optional[str] = None,
        last_event_description: Optional[str] = None,
        game_date_info: Optional[Dict[str, Any]] = None,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        last_event_concluded: bool = True,
        last_round_full_story: str = "",
        activated_foreshadowing: Optional[Dict[str, Any]] = None,
        character_habits: Optional[list] = None,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> GameEvent:
        """Generate a game event based on player state."""
        # Check for preset milestone events first
        if week is not None:
            preset_event = self._get_preset_milestone_event(week, language, player_state)
            if preset_event:
                observe_story(
                    preset_event.event_description, entry="preset", phase="selected",
                    old_action="accept", language=language, state=player_state, settings=character_settings,
                )
                logger.info(f"Using preset milestone event for 第{week + 1}周")
                return preset_event

        # Check cache (bypass if force is True)
        if self.cache and not force:
            cached_event = self.cache.get(player_state, language)
            if cached_event:
                logger.info("Using cached event")
                return cached_event

        return self.story_gen.generate_event(
            player_state=player_state,
            language=language,
            retry_count=retry_count,
            character_settings=character_settings,
            stream_callback=stream_callback,
            four_week_summary=four_week_summary,
            yearly_summary=yearly_summary,
            opening_story=opening_story,
            last_event_description=last_event_description,
            game_date_info=game_date_info,
            pending_storylines=pending_storylines,
            established_facts=established_facts,
            last_event_concluded=last_event_concluded,
            last_round_full_story=last_round_full_story,
            activated_foreshadowing=activated_foreshadowing,
            character_habits=character_habits,
            option_generator=self.option_gen,
            cache=self.cache,
            status_callback=status_callback,
        )

    def generate_round_event(
        self,
        player_state: Dict[str, Any],
        language: str,
        round_number: int,
        round_context: str,
        character_settings: Optional[Dict[str, Any]] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
        relationship_events: Optional[list] = None,
        historical_weekly_summary: Optional[str] = None,
        historical_yearly_summary: Optional[str] = None,
        game_date_info: Optional[Dict[str, Any]] = None,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        last_event_concluded: bool = True,
        last_round_full_story: str = "",
        activated_foreshadowing: Optional[Dict[str, Any]] = None,
        character_habits: Optional[list] = None,
        world_model=None,
        new_character: Optional[Dict[str, Any]] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        operation_id: Optional[str] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
    ) -> GameEvent:
        """Generate a single round's story and options."""
        parent_context = current_request_context()
        effective_operation_id = (
            operation_id
            or (parent_context.operation_id if parent_context is not None else None)
            or resolve_operation_id(None)
        )
        context = replace(
            parent_context or RequestContext(request_id=resolve_request_id(None)),
            request_id=(
                parent_context.request_id
                if parent_context is not None
                else resolve_request_id(None)
            ),
            operation_id=effective_operation_id,
            feature=(
                parent_context.feature
                if parent_context is not None and parent_context.feature
                else "story_generation"
            ),
            operation="round_generation",
        )
        with request_context(context):
            return self.story_gen.generate_round_event(
                player_state=player_state,
                language=language,
                round_number=round_number,
                round_context=round_context,
                character_settings=character_settings,
                stream_callback=stream_callback,
                relationship_events=relationship_events,
                historical_weekly_summary=historical_weekly_summary,
                historical_yearly_summary=historical_yearly_summary,
                game_date_info=game_date_info,
                pending_storylines=pending_storylines,
                established_facts=established_facts,
                last_event_concluded=last_event_concluded,
                last_round_full_story=last_round_full_story,
                activated_foreshadowing=activated_foreshadowing,
                character_habits=character_habits,
                world_model=world_model,
                option_generator=self.option_gen,
                new_character=new_character,
                status_callback=status_callback,
                operation_id=effective_operation_id,
                generation_tracker=generation_tracker,
            )

    def generate_options_only(
        self,
        story_description: str,
        player_state: Dict[str, Any],
        character_settings: Optional[Dict[str, Any]] = None,
        language: str = "zh",
        retry_count: int = 3,
        generation_tracker: Optional[GenerationCallTracker] = None,
        *,
        allow_contextual_fallback: bool = True,
    ) -> GameEvent:
        """Generate options for an existing story."""
        if generation_tracker is None:
            budget = resolve_narrative_budget(
                NarrativeKind.ROUND,
                GenerationOperation.GENERATE,
                self.quality_level,
                language,
                daily_state=player_state,
            )
            generation_tracker = GenerationCallTracker(round_provider_budget(budget))
        retry_count = min(retry_count, generation_tracker.budget.option_call_limit)
        return self.option_gen.generate_options_only(
            story_description=story_description,
            player_state=player_state,
            character_settings=character_settings,
            language=language,
            retry_count=retry_count,
            generation_tracker=generation_tracker,
            allow_contextual_fallback=allow_contextual_fallback,
        )

    def compress_story(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """Compress a story into a summary and evaluate storyline status."""
        return self.summary_gen.compress_story(
            story=story,
            choice=choice,
            language=language,
            pending_storylines=pending_storylines,
            established_facts=established_facts,
            character_habits=character_habits,
        )

    def compress_narrative(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list[Any]] = None,
        pending_causes: Optional[list[Any]] = None,
    ) -> Dict[str, Any]:
        """Narrative compression only (parallel-friendly)."""
        return self.summary_gen.compress_narrative(
            story=story,
            choice=choice,
            language=language,
            pending_storylines=pending_storylines,
            pending_causes=pending_causes,
        )

    def extract_world_updates(
        self,
        story: str,
        choice: str,
        language: str,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """World state extraction only (parallel-friendly)."""
        return self.summary_gen.extract_world_updates(
            story=story,
            choice=choice,
            language=language,
            established_facts=established_facts,
            character_habits=character_habits,
        )

    def extract_daily_world_projection(
        self,
        story: str,
        options: List[Any],
        tracked_state: Any = None,
        *,
        language: str = "zh",
        retry_count: int = 2,
        reduced_tokens: bool = False,
    ):
        """Extract the typed daily projection; legacy weekly extraction stays separate."""
        return self.summary_gen.extract_daily_world_projection(
            story,
            options,
            tracked_state,
            language=language,
            retry_count=retry_count,
            reduced_tokens=reduced_tokens,
        )

    def compress_and_extract(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """P1-成本优化：叙事压缩 + 世界状态提取合并为一次 LLM 调用。"""
        return self.summary_gen.compress_and_extract(
            story=story,
            choice=choice,
            language=language,
            pending_storylines=pending_storylines,
            established_facts=established_facts,
            character_habits=character_habits,
        )

    def generate_weekly_summary(
        self,
        rounds: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]],
        language: str,
        game_date_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate weekly summary and bonus effects."""
        return self.summary_gen.generate_weekly_summary(
            rounds=rounds,
            character_settings=character_settings,
            language=language,
            game_date_info=game_date_info,
        )

    def generate_four_week_summary(
        self,
        stories: List[str],
        decisions: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]] = None,
        language: str = "zh",
        game_date_info: Optional[Dict[str, Any]] = None,
        is_current: Optional[Callable[[], bool]] = None,
        on_declined: Optional[Callable[[], None]] = None,
    ) -> str:
        """Generate a summary for the past 4 weeks."""
        return self.summary_gen.generate_four_week_summary(
            stories=stories,
            decisions=decisions,
            character_settings=character_settings,
            language=language,
            game_date_info=game_date_info,
            is_current=is_current,
            on_declined=on_declined,
        )

    def generate_yearly_summary(
        self,
        four_week_summaries: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]] = None,
        start_week: int = 0,
        end_week: int = 47,
        language: str = "zh",
        game_date_info: Optional[Dict[str, Any]] = None,
        is_current: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Generate a yearly summary based on 4-week summaries."""
        return self.summary_gen.generate_yearly_summary(
            four_week_summaries=four_week_summaries,
            character_settings=character_settings,
            start_week=start_week,
            end_week=end_week,
            language=language,
            game_date_info=game_date_info,
            is_current=is_current,
        )

    def rewrite_story_segment(
        self,
        full_story: str,
        segment_to_replace: str,
        user_instruction: str,
        character_settings: Optional[Dict[str, Any]],
        story_context: str,
        language: str = "zh",
        stream_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        world_model=None,
        player_state: Optional[Dict[str, Any]] = None,
        generation_tracker: Optional[RevisionTracker] = None,
    ) -> str:
        """Rewrite a specified segment of the story."""
        return self.rewriter.rewrite_story_segment(
            full_story=full_story,
            segment_to_replace=segment_to_replace,
            user_instruction=user_instruction,
            character_settings=character_settings,
            story_context=story_context,
            language=language,
            stream_callback=stream_callback,
            status_callback=status_callback,
            world_model=world_model,
            player_state=player_state,
            generation_tracker=generation_tracker,
        )

    def regenerate_story(
        self,
        player_state: Dict[str, Any],
        character_settings: Optional[Dict[str, Any]],
        story_context: str,
        language: str = "zh",
        stream_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        world_model=None,
        opening_story: Optional[str] = None,
        last_event_description: Optional[str] = None,
    ) -> str:
        """Regenerate the entire round's story."""
        return self.rewriter.regenerate_story(
            player_state=player_state,
            character_settings=character_settings,
            story_context=story_context,
            language=language,
            stream_callback=stream_callback,
            status_callback=status_callback,
            world_model=world_model,
            opening_story=opening_story,
            last_event_description=last_event_description,
        )

    # ==================== Backward Compat Helpers ====================

    @staticmethod
    def _get_phase_from_state(player_state: Dict[str, Any]) -> str:
        """Determine life phase from player state."""
        return StoryGenerator._get_phase_from_state(player_state)

    @staticmethod
    def _clean_summary_text(summary: str) -> str:
        """Clean summary text (delegates to SummaryGenerator)."""
        return SummaryGenerator._clean_summary_text(summary)

    @staticmethod
    def _extract_summary_from_raw(
        content: str, original_story: str, language: str
    ) -> str:
        """Extract summary from raw response (delegates to SummaryGenerator)."""
        return SummaryGenerator._extract_summary_from_raw(
            content, original_story, language
        )
