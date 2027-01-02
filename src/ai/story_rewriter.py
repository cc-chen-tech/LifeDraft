"""Story rewriting service.

Handles segment-level story rewriting and full story regeneration.
"""

import json
import logging
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from config.feature_flags import get_feature
from config.prompts import get_story_only_prompt
from config.prompts.story_prompts import _build_zh_chapter_constraint, build_current_story_facts
from src.ai.budgets import (GenerationCallTracker,
                            GenerationOperation, NarrativeBudget,
                            NarrativeKind, format_length_requirement,
                            resolve_narrative_budget,
                            round_provider_budget)
from src.ai.client import AIClient
from src.ai.narrative_body import MissingNarrativeBody, require_narrative
from src.ai.professional_risk import apply_professional_risk_guardrail, guard_display_claims
from src.ai.prose_length import (
    StoryTooLongError,
    check_prose_limit,
    generate_bounded_prose,
    notify_prose_retry,
    replacement_length_hint,
)
from src.ai.quick_validator import render_quick_retry_issue
from src.ai.story_exceptions import (
    StoryGenerationFailure,
    StoryRewriteFailure,
    UnresolvedProfessionalClaim,
)
from src.ai.system_prompts import get_system_prompt
from src.game.daily_timeline import is_daily_timeline
from src.game.prior_narrative import narrative_person, perspective_of
from src.game.story_edit import selection_bounds
from src.observability.story_policy_shadow import observe_story

if TYPE_CHECKING:
    from src.ai.quick_validator import QuickValidationResult

logger = logging.getLogger(__name__)


def _guard_regeneration(text: str, language: str) -> str:
    guarded = guard_display_claims(text, language)
    if guarded is None:
        raise UnresolvedProfessionalClaim("unsafe_professional_guarantee")
    return guarded


def _merge_selection(
    story: str, bounds: Optional[tuple[str, str]], *,
    on_invalid: Optional[Callable[[str], None]] = None,
) -> str:
    def require(text: str, field: str) -> str:
        try:
            return require_narrative(text, field)
        except MissingNarrativeBody:
            if on_invalid:
                on_invalid(text)
            raise

    if bounds is None:
        return require(story, "rewritten_story")
    prefix, suffix = bounds
    # Accept the legacy complete-draft response only with exact immutable edges.
    start, end = "<replacement>", "</replacement>"
    tagged = story.strip()
    if tagged.startswith(start) and tagged.endswith(end):
        replacement = tagged[len(start):-len(end)]
    elif story.startswith(prefix) and story.endswith(suffix):
        replacement = story[len(prefix):len(story) - len(suffix)]
    else:
        raise ValueError("rewrite_outside_selection")
    replacement = require(replacement, "replacement")
    if start in replacement or end in replacement:
        raise ValueError("invalid_replacement")
    return prefix + replacement + suffix


class RevisionTracker(GenerationCallTracker):
    """Share one deadline through a revision, validation and replacement options."""

    @classmethod
    def for_edit(
        cls, generator: Any, language: str, *, daily: bool, original_story: str, state: Any = None
    ) -> "RevisionTracker":
        # A session may supply its own rewriter with a tighter quality tier.
        rewriter = getattr(generator, "rewriter", generator)
        return cls(
            getattr(rewriter, "quality_level", "expert"),
            language,
            daily=daily,
            original_story=original_story, state=state,
        )

    def __init__(
        self,
        quality_level: str,
        language: str,
        *,
        daily: bool,
        original_story: Optional[str] = None,
        operation: GenerationOperation = GenerationOperation.REWRITE,
        state: Any = None,
    ) -> None:
        budget = resolve_narrative_budget(
            NarrativeKind.ROUND,
            operation,
            quality_level,
            language,
            original_story=original_story, daily_state=state if daily else None,
        )
        if daily and operation == GenerationOperation.REWRITE and not budget.listening:
            # The usual 20% rewrite margin cannot enlarge a daily chapter past
            # its publication limit. The original save is never trimmed in place.
            chapter = resolve_narrative_budget(
                NarrativeKind.ROUND, GenerationOperation.GENERATE, quality_level, language
            )
            limit = min(budget.length.target_max, chapter.length.target_max)
            band = replace(
                budget.length, target_min=min(budget.length.target_min, limit), target_max=limit
            )
            budget = replace(budget, length=band)
        super().__init__(round_provider_budget(budget))
        # Weekly saves retain their legacy prompt and length handling even when
        # retries and options share the same transport budget.
        self.narrative_budget = (
            budget if daily or get_feature("unified_narrative_budgets") else None
        )


class StoryRewriter:
    """Rewrites or regenerates stories."""

    def __init__(self, client: AIClient, quality_level: str = "expert"):
        self.client = client
        self.quality_level = str(quality_level or "expert")

    def _call_prose(
        self,
        generation_tracker: Optional[RevisionTracker],
        *,
        status_callback: Optional[Callable[[str], None]] = None,
        selection: Optional[tuple[str, str]] = None,
        shadow_entry: str = "rewrite",
        **call_kwargs: Any,
    ) -> str:
        call_kwargs["stream_callback"] = None

        def rejected(text: str) -> None:
            # Report only the rejected body, never the immutable edges of a selection.
            observe_story(
                text, entry="selection" if selection else shadow_entry, phase="normalize",
                old_action="reject", language=call_kwargs.get("language", ""), owner=self,
            )

        if generation_tracker is None or generation_tracker.narrative_budget is None:
            story = self.client.call(generation_tracker=generation_tracker, **call_kwargs)
            return _merge_selection(story, selection, on_invalid=rejected)
        prompt = call_kwargs.pop("user_prompt")
        timeout = call_kwargs.pop("request_timeout", None)
        call_kwargs.setdefault("thinking", False)

        def generate(request: str) -> str:
            generation_tracker.consume("prose")
            story = self.client.call(
                user_prompt=request,
                request_timeout=generation_tracker.cap_timeout(timeout),
                generation_tracker=generation_tracker,
                **call_kwargs,
            )
            if not story.strip():
                rejected(story)
                raise ValueError("Empty story revision")
            return _merge_selection(story, selection, on_invalid=rejected)

        return generate_bounded_prose(
            prompt, generation_tracker, generate, status_callback=status_callback, selection=selection,
            shadow_owner=self,
        )

    @staticmethod
    def _check_revision(
        story: str, settings: Optional[Dict[str, Any]], language: str,
        state: Optional[Dict[str, Any]] = None,
    ) -> "QuickValidationResult":
        from config.prompts._helpers import _collect_available_people
        from src.ai.quick_validator import quick_validate_story

        return quick_validate_story(
            story_text=story,
            perspective=perspective_of(state or {}),
            character_settings=settings or {},
            available_people=[
                person["name"]
                for person in _collect_available_people(settings or {})
                if person.get("name")
            ],
            language=language,
        )

    def _call_consistency_repair(
        self,
        settings: Optional[Dict[str, Any]],
        *,
        shadow_entry: str,
        shadow_state: Optional[Dict[str, Any]],
        edit_source: str = "",
        **kwargs: Any,
    ) -> str:
        """Check the actual edited draft locally before the consistency judge sees it."""
        story = self._call_prose(shadow_entry=shadow_entry, **kwargs)
        result = self._check_revision(story, settings, kwargs["language"], shadow_state)
        observe_story(
            story, entry=shadow_entry, phase="quick", language=kwargs["language"], owner=self,
            old_action="accept" if result.passed else "reject", state=shadow_state,
            settings=settings, budget=getattr(kwargs.get("generation_tracker"), "budget", None),
            edit_source=edit_source,
        )
        if not result.passed:
            raise StoryGenerationFailure(
                "Story revision failed local validation", findings=result.hard_findings
            )
        return story

    @staticmethod
    def _normalize_story_for_rewrite_comparison(story: str) -> str:
        """Remove formatting-only differences when validating rewrite output."""
        normalized_lines = [line.rstrip() for line in story.replace("\r\n", "\n").split("\n")]
        while normalized_lines and not normalized_lines[0].strip():
            normalized_lines.pop(0)
        while normalized_lines and not normalized_lines[-1].strip():
            normalized_lines.pop()

        result: list[str] = []
        previous_blank = False
        for line in normalized_lines:
            is_blank = not line.strip()
            if is_blank and previous_blank:
                continue
            result.append(line)
            previous_blank = is_blank
        return "\n".join(result)

    @staticmethod
    def _build_rewrite_title_constraint(
        player_state: Optional[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]],
        language: str,
    ) -> str:
        """Keep rewrite output on the same title/timeline contract as generation."""
        if is_daily_timeline(player_state):
            return (
                "日期由界面统一展示。保留原有正文格式，不加标题或日期行。"
                if language == "zh" else
                "The interface displays the date. Keep the prose format without a heading or date line."
            )
        if language != "zh":
            return ""

        state = player_state or {}
        raw_week = int(state.get("week", 0) or 0)
        current_round = int(state.get("current_round", 0) or 0)
        rounds_per_week = int(state.get("rounds_per_week", 3) or 3)
        total_chapter = raw_week * rounds_per_week + current_round + 1
        chapter_constraint = _build_zh_chapter_constraint(
            total_chapter,
            raw_week,
            current_round,
            character_settings,
        )
        return f"""{chapter_constraint}
【改写标题同步要求】
- 如果原故事标题与上述标题约束冲突，必须在改写后替换为正确标题。
- 不要保留旧的章回体标题、古风对仗标题或与当前时间线不符的标题。
"""

    # -------------------- Public API --------------------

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
        """
        Rewrite a specified segment of the story.

        Args:
            full_story: Current complete story
            segment_to_replace: Segment to rewrite
            user_instruction: User's rewrite request
            character_settings: Character settings
            story_context: Previous story context (summary)
            language: Language code
            stream_callback: Optional streaming callback
            status_callback: Optional status callback for validation
            world_model: WorldModel for consistency validation
            player_state: Player state dict for validation

        Returns:
            Rewritten complete story
        """
        person = narrative_person(perspective_of(player_state or {}), language)
        segment_to_replace = segment_to_replace or full_story
        bounds = selection_bounds(full_story, segment_to_replace)
        selection = bounds if segment_to_replace != full_story else None
        logger.info(f"Rewriting story segment: {len(segment_to_replace)} chars")
        generation_tracker = generation_tracker or RevisionTracker(
            self.quality_level,
            language,
            daily=is_daily_timeline(player_state), state=player_state,
            original_story=full_story,
        )
        narrative_budget = generation_tracker.narrative_budget
        title_constraint = self._build_rewrite_title_constraint(
            player_state,
            character_settings,
            language,
        )

        current_facts = build_current_story_facts(player_state or {}, language)
        length_hint = format_length_requirement(narrative_budget) if narrative_budget else ""
        if selection:
            title_constraint = ""
            if narrative_budget:
                try:
                    length_hint = replacement_length_hint(selection, segment_to_replace, narrative_budget)
                except StoryTooLongError as exc:
                    raise StoryRewriteFailure("no_space_for_replacement") from exc
        if language == "zh":
            target = f"【需要改写的段落】\n{segment_to_replace}\n" if selection else ""
            output_rule = (
                "5. 仅返回 <replacement>改写后的选区</replacement>。不重复前后文。"
                if selection else
                "5. 只返回改写后的完整故事，不要任何解释或JSON格式"
            )
            prompt = f"""你是一位才华横溢的小说家。请改写{"以下故事中的指定段落" if selection else "以下完整故事"}，同时保持故事的连贯性和逻辑一致性。

【当前完整故事】
{full_story}

{target}
【用户的改写要求】
{user_instruction}

【角色设定】
{json.dumps(character_settings, ensure_ascii=False, indent=2) if character_settings else '无'}
{current_facts}

【之前的故事脉络】
{story_context if story_context else '无'}

{title_constraint}

旁白用{person}。对白、日记和书信保留原有的人称。
1. 满足用户的改写要求
2. 保持与前后文的逻辑一致性
3. 保持与角色设定的一致性
4. 保持故事的文学性和流畅性
{output_rule}
{length_hint}
"""
        else:
            target = f"[Segment to Rewrite]\n{segment_to_replace}\n" if selection else ""
            output_rule = (
                "5. Return ONLY <replacement>new selected passage</replacement>. Omit all "
                "surrounding text."
                if selection else
                "5. Return ONLY the complete rewritten story, no explanations or JSON format"
            )
            prompt = f"""You are a talented novelist. Please rewrite {"the specified segment of the following story" if selection else "the following complete story"} while maintaining narrative coherence and logical consistency.

[Current Full Story]
{full_story}

{target}
[User's Rewrite Request]
{user_instruction}

[Character Settings]
{json.dumps(character_settings, indent=2) if character_settings else 'None'}
{current_facts}

[Previous Story Context]
{story_context if story_context else 'None'}

{title_constraint}

Use {person} narration. Keep the original voice of dialogue, diaries and letters.
1. Satisfy the user's rewrite requirements
2. Maintain logical consistency with the surrounding text
3. Maintain consistency with character settings
4. Keep the story's literary quality and flow
{output_rule}
{length_hint}
"""

        sys_prompt = get_system_prompt("story_rewriter", language)

        try:
            rewritten_story = self._call_prose(
                generation_tracker,
                selection=selection,
                language=language,
                system_prompt=sys_prompt,
                user_prompt=prompt,
                temperature=0.8,
                max_tokens=(
                    narrative_budget.max_output_tokens if narrative_budget is not None else 4096
                ),
                stream_callback=None,
                frequency_penalty=0.3,
                presence_penalty=0.3,
                thinking=False,
            )

            rewritten_story = self._quick_validate_and_retry_rewrite(
                rewritten_story=rewritten_story, edit_source=full_story,
                selection=selection,
                player_state=player_state,
                character_settings=character_settings or {},
                original_prompt=prompt,
                sys_prompt=sys_prompt,
                language=language,
                status_callback=status_callback,
                narrative_budget=narrative_budget,
                generation_tracker=generation_tracker,
            )

            # ★ 一致性校验（如果有 world_model）- 复用 StoryGenerator 的方法
            if world_model and player_state:
                from src.ai.story_generator import StoryGenerator

                # 创建临时 StoryGenerator 实例来复用验证方法
                temp_generator = StoryGenerator(self.client, quality_level=self.quality_level)
                rewritten_story = temp_generator._validate_and_retry_story(
                    story_text=rewritten_story,
                    selection_only=selection is not None,
                    shadow_entry="selection" if selection else "rewrite",
                    edit_source=full_story, world_model=world_model,
                    player_state=player_state,
                    character_settings=character_settings or {},
                    language=language,
                    original_prompt=prompt,
                    sys_prompt=sys_prompt,
                    stream_callback=None,
                    status_callback=status_callback,
                    narrative_budget=narrative_budget,
                    generation_tracker=generation_tracker,
                    story_call=(
                        partial(
                            self._call_consistency_repair, character_settings,
                            shadow_entry="selection" if selection else "rewrite",
                            shadow_state=player_state, edit_source=full_story,
                            status_callback=status_callback, selection=selection,
                        )
                        if narrative_budget is not None or selection
                        else None
                    ),
                )

            rewritten_story = apply_professional_risk_guardrail(
                rewritten_story,
                language=language,
            )
            # A consistency repair or guardrail can also change unselected text.
            if selection:
                rewritten_story = _merge_selection(rewritten_story, selection)
            assembled = self._check_revision(rewritten_story, character_settings, language, player_state)
            observe_story(
                rewritten_story, entry="selection" if selection else "rewrite", phase="assembled",
                edit_source=full_story,
                old_action="accept" if assembled.passed else "reject", language=language,
                owner=self, state=player_state, settings=character_settings, budget=narrative_budget,
            )
            if not assembled.passed:
                raise ValueError("invalid_assembled_story")
            if self._normalize_story_for_rewrite_comparison(
                rewritten_story
            ) == self._normalize_story_for_rewrite_comparison(full_story):
                raise ValueError("Story rewrite did not change the submitted story")
            if narrative_budget is not None:
                check_prose_limit(rewritten_story, narrative_budget)
            if stream_callback:
                stream_callback(rewritten_story)
            return rewritten_story

        except Exception as e:
            logger.warning("Story rewrite failed error_type=%s", type(e).__name__)
            raise StoryRewriteFailure(f"Story rewrite failed: {e}") from e

    def _quick_validate_and_retry_rewrite(
        self,
        rewritten_story: str,
        character_settings: Dict[str, Any],
        original_prompt: str,
        sys_prompt: str,
        language: str,
        status_callback: Optional[Callable[[str], None]] = None,
        narrative_budget: Optional[NarrativeBudget] = None,
        generation_tracker: Optional[RevisionTracker] = None,
        selection: Optional[tuple[str, str]] = None,
        player_state: Optional[Dict[str, Any]] = None,
        edit_source: str = "",
    ) -> str:
        """Fast local validation for segment rewrite output."""
        if not rewritten_story.strip():
            raise ValueError("empty_rewrite")

        result = self._check_revision(rewritten_story, character_settings, language, player_state)
        observe_story(
            rewritten_story, entry="selection" if selection else "rewrite", phase="quick", language=language,
            old_action="accept" if result.passed else "reject", owner=self,
            state=player_state, settings=character_settings, budget=narrative_budget,
            edit_source=edit_source,
        )
        if result.passed:
            return rewritten_story

        logger.warning("[StoryRewrite] Quick validation failed count=%d", len(result.issues))

        daily = is_daily_timeline(player_state)
        retry_lines = "\n".join(
            f"- {render_quick_retry_issue(issue, daily=daily)}" for issue in result.issues
        )
        if language == "zh":
            retry_prompt = (
                original_prompt
                + "\n\n【改写一致性修正 - 必须重写】\n"
                + "上一版改写故事存在以下问题：\n"
                + retry_lines
                + "\n请按原定范围和格式重新改写，严格遵守角色设定、现实主义世界边界和预设关键人物关系。"
            )
        else:
            retry_prompt = (
                original_prompt
                + "\n\n[Rewrite Consistency Fix - Rewrite Required]\n"
                + "The previous rewritten story had these issues:\n"
                + retry_lines
                + "\nKeep the requested scope and output format. Follow the character setup, world boundary, and preset key people relationships."
            )

        notify_prose_retry(generation_tracker, status_callback, include_retrying=True)
        retry_story = self._call_prose(
            generation_tracker,
            selection=selection,
            language=language,
            system_prompt=sys_prompt,
            user_prompt=retry_prompt,
            temperature=0.65,
            max_tokens=(
                narrative_budget.max_output_tokens if narrative_budget is not None else 4096
            ),
            stream_callback=None,
            frequency_penalty=0.3,
            presence_penalty=0.3,
            thinking=False,
        )
        retry_result = self._check_revision(retry_story, character_settings, language, player_state)
        observe_story(
            retry_story, entry="selection" if selection else "rewrite", phase="quick", language=language,
            old_action="accept" if retry_result.passed else "reject", owner=self,
            state=player_state, settings=character_settings, budget=narrative_budget,
            edit_source=edit_source,
        )
        if retry_result.passed:
            return retry_story

        if retry_result.issues == ["unsafe_professional_guarantee"]:
            return apply_professional_risk_guardrail(retry_story, language=language)

        logger.warning(
            "[StoryRewrite] Quick validation retry failed count=%d",
            len(retry_result.issues),
        )
        raise ValueError("Story rewrite quick validation failed: " + "; ".join(retry_result.issues))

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
        """
        Regenerate the entire round's story.

        Args:
            player_state: Current player state
            character_settings: Character settings
            story_context: Previous story context (summary)
            language: Language code
            stream_callback: Optional streaming callback
            status_callback: Optional status callback for validation
            world_model: WorldModel for consistency validation
            opening_story: Opening story for context
            last_event_description: Last event description

        Returns:
            Newly generated story text
        """
        logger.info("Regenerating entire story")
        generation_tracker = RevisionTracker(
            self.quality_level,
            language,
            daily=is_daily_timeline(player_state), state=player_state,
            operation=GenerationOperation.REGENERATE,
        )
        narrative_budget = generation_tracker.narrative_budget

        # Determine life phase
        week = player_state.get("week", 0)
        if week < 24:
            current_phase = "early_career"
        elif week < 48:
            current_phase = "establishing"
        elif week < 72:
            current_phase = "growth"
        else:
            current_phase = "consolidation"

        # Derive context from parameters
        if not last_event_description:
            decision_history = player_state.get("decision_history", [])
            if decision_history:
                last_event_description = decision_history[-1].get("event")

        story_prompt = get_story_only_prompt(
            player_state,
            language,
            current_phase,
            character_settings,
            opening_story,
            last_event_description,
            None,
            None,
            quality_level=self.quality_level,
        )

        # Add previous story context
        if story_context:
            if language == "zh":
                story_prompt = f"""【之前的故事脉络】
{story_context}

{story_prompt}

请根据以上上下文，生成一个全新的故事，确保与之前的故事保持逻辑一致性。"""
            else:
                story_prompt = f"""[Previous Story Context]
{story_context}

{story_prompt}

Please generate a brand new story based on the above context, ensuring logical consistency with the previous story."""

        sys_prompt = get_system_prompt("story_novelist", language)

        try:
            regenerated_story = self._call_prose(
                generation_tracker,
                shadow_entry="regenerate",
                status_callback=status_callback,
                language=language,
                system_prompt=sys_prompt,
                user_prompt=story_prompt,
                temperature=0.75,  # 从 1.0 降至 0.75，减少幻觉
                max_tokens=(
                    narrative_budget.max_output_tokens if narrative_budget is not None else 4096
                ),
                stream_callback=stream_callback,
                frequency_penalty=0.3,
                presence_penalty=0.3,
                thinking=False,
            )

            quick_result = self._check_revision(regenerated_story, character_settings, language, player_state)
            observe_story(
                regenerated_story, entry="regenerate", phase="quick", language=language,
                old_action="accept" if quick_result.passed else "reject", owner=self,
                state=player_state, settings=character_settings, budget=narrative_budget,
            )
            if not quick_result.passed:
                logger.warning(
                    "[StoryRegenerate] Quick validation failed count=%d",
                    len(quick_result.issues),
                )
                daily = is_daily_timeline(player_state)
                retry_lines = "\n".join(
                    f"- {render_quick_retry_issue(issue, daily=daily)}" for issue in quick_result.issues
                )
                if language == "zh":
                    retry_prompt = (
                        story_prompt
                        + "\n\n【快速一致性修正 - 必须重写】\n"
                        + "上一版重新生成故事存在以下问题：\n"
                        + retry_lines
                        + "\n请重新生成故事，严格遵守角色设定、现实主义世界边界和预设关键人物关系。"
                    )
                else:
                    retry_prompt = (
                        story_prompt
                        + "\n\n[Quick Consistency Fix - Regenerate Required]\n"
                        + "The previous regenerated story had these issues:\n"
                        + retry_lines
                        + "\nRegenerate the story while strictly following the character setup, realistic-world boundary, and preset key people relationships."
                    )
                notify_prose_retry(generation_tracker, status_callback)
                regenerated_story = self._call_prose(
                    generation_tracker,
                    shadow_entry="regenerate",
                    status_callback=status_callback,
                    language=language,
                    system_prompt=sys_prompt,
                    user_prompt=retry_prompt,
                    temperature=0.65,
                    max_tokens=(
                        narrative_budget.max_output_tokens
                        if narrative_budget is not None
                        else 4096
                    ),
                    stream_callback=stream_callback,
                    frequency_penalty=0.3,
                    presence_penalty=0.3,
                    thinking=False,
                )
                retry_result = self._check_revision(regenerated_story, character_settings, language, player_state)
                observe_story(
                    regenerated_story, entry="regenerate", phase="quick", language=language,
                    old_action="accept" if retry_result.passed else "reject", owner=self,
                    state=player_state, settings=character_settings, budget=narrative_budget,
                )
                if not retry_result.passed:
                    if retry_result.issues == ["unsafe_professional_guarantee"]:
                        # Correct the whole bilingual claim in one pass. A
                        # second edit could repeat the caution and exceed the limit.
                        regenerated_story = _guard_regeneration(regenerated_story, language)
                    else:
                        raise ValueError(
                            "Story regenerate quick validation failed: "
                            + "; ".join(retry_result.issues)
                        )

            # ★ 一致性校验（如果有 world_model）- 复用 StoryGenerator 的方法
            if world_model and player_state:
                from src.ai.story_generator import StoryGenerator

                # 创建临时 StoryGenerator 实例来复用验证方法
                temp_generator = StoryGenerator(self.client, quality_level=self.quality_level)
                regenerated_story = temp_generator._validate_and_retry_story(
                    story_text=regenerated_story,
                    shadow_entry="regenerate",
                    world_model=world_model,
                    player_state=player_state,
                    character_settings=character_settings or {},
                    language=language,
                    original_prompt=story_prompt,
                    sys_prompt=sys_prompt,
                    stream_callback=None,
                    status_callback=status_callback,
                    narrative_budget=narrative_budget,
                    generation_tracker=generation_tracker,
                    story_call=(
                        partial(
                            self._call_consistency_repair, character_settings,
                            shadow_entry="regenerate", shadow_state=player_state,
                            status_callback=status_callback,
                        )
                        if narrative_budget is not None
                        else partial(
                            temp_generator._call_required_round_story,
                            claim_guard=_guard_regeneration,
                        )
                    ),
                )

            # Late consistency edits can introduce new claims, including
            # ones in the other language. Check the actual text before callbacks.
            final = guard_display_claims(regenerated_story, language)
            try:
                if final is None:
                    raise UnresolvedProfessionalClaim("unsafe_professional_guarantee")
                if narrative_budget is not None:
                    check_prose_limit(final, narrative_budget)
            except (UnresolvedProfessionalClaim, StoryTooLongError):
                observe_story(
                    final if final is not None else regenerated_story,
                    entry="regenerate", phase="assembled", old_action="reject",
                    language=language, owner=self, state=player_state,
                    settings=character_settings, budget=narrative_budget,
                )
                raise
            observe_story(
                final, entry="regenerate", phase="assembled", old_action="accept",
                language=language, owner=self, state=player_state,
                settings=character_settings, budget=narrative_budget,
            )
            if stream_callback:
                stream_callback(final)
            return final

        except UnresolvedProfessionalClaim:
            raise
        except Exception as e:
            logger.error("Regeneration failed error_type=%s", type(e).__name__)
            if narrative_budget is not None or isinstance(e, MissingNarrativeBody):
                raise StoryRewriteFailure(f"Story regeneration failed: {e}") from e
            if language == "zh":
                return "生成故事失败，请重试。"
            else:
                return "Failed to generate story, please try again."
