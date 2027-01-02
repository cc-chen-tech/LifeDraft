"""Finish a validated round without exposing its prose to option retries."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from src.ai.budgets import (
    GenerationBudgetError,
    GenerationCallTracker,
    GenerationDeadlineExceeded,
    resolve_display_budget,
)
from src.ai.models import EventOption, GameEvent, StoryDeliveryNotice
from src.ai.narrative_body import is_plain_narrative
from src.ai.option_generator import RESOURCE_EFFECT_LIMIT, OptionGenerator
from src.ai.prompt_sanitizer import sanitize_user_choice
from src.ai.quick_validator import QuickValidator, quick_validate_story
from src.ai.story_exceptions import GenerationFailureCode, StoryGenerationFailure
from src.game.constants import GENERIC_CHARACTER_NAMES
from src.game.effects import RESOURCE_EFFECT_KEYS
from src.observability.diagnostics import emit_diagnostic

_MENU_ACTION = re.compile(
    r'^(?:请)?(?:点击|点按|按下|选择)\s*[「“【"]?(?:存档|读档|结束(?:本)?回合|下一回合)'
    r'[」”】"]?(?:按钮|键)?[。！!]*$'
)


@dataclass
class RoundOptionRecovery:
    """Only this request owns the decision to keep, replace or fill each slot."""

    story: str
    language: str
    character_settings: Optional[dict[str, Any]]
    available_people: list[str]
    reasons: list[str] = field(default_factory=list)
    rejected: set[str] = field(default_factory=set, repr=False)
    fallback_count: int = 0

    def screen(self, options: list[EventOption]) -> list[EventOption]:
        usable = []
        for option in options:
            reason = self._rejection(option)
            if reason:
                self.reasons.append(reason)
                self.rejected.add(option.text)
            else:
                usable.append(option)
        return usable

    def _rejection(self, option: EventOption) -> Optional[str]:
        text = option.text.strip()
        if not is_plain_narrative(text):
            return "option_format"
        if (
            _MENU_ACTION.fullmatch(text)
            or re.search(r"[<>\r\n]|javascript:", text, re.I)
            or sanitize_user_choice(text) != text
        ):
            return "option_unsafe"
        if not option.effects:
            return "option_effect_format"
        for name in option.effects.get("relationships", {}):
            if (
                name not in self.available_people
                and name not in GENERIC_CHARACTER_NAMES
                and (
                    name.casefold() not in self.story.casefold()
                    or QuickValidator.only_embedded_title(name, self.story, self.language, self.available_people)
                )
            ):
                return "option_cast"
        check = quick_validate_story(
            text, self.character_settings, self.available_people, language=self.language
        )
        for finding in check.hard_findings:
            # A choice may speak in the first person and need not repeat the entire cast.
            if finding.code in {"FIRST_PERSON_NARRATION", "REQUIRED_CAST_MISSING"}:
                continue
            if finding.code == "HIGH_CONFIDENCE_UNKNOWN_PERSON":
                return "option_cast"
            return "option_unsafe"
        return None

    def incomplete(self, data: Optional[dict[str, Any]]) -> None:
        if not data or not isinstance(data.get("options"), list):
            self.reasons.append("option_format")
        elif not self.reasons:
            self.reasons.append("option_incomplete")

    def record_error(self, error: Exception) -> None:
        if isinstance(error, GenerationDeadlineExceeded):
            self.reasons.append("option_deadline")
        elif isinstance(error, GenerationBudgetError):
            self.reasons.append("option_budget")
        else:
            self.reasons.append("option_provider")

    def notice(self, attempts_used: int) -> StoryDeliveryNotice:
        if self.language == "zh":
            reason = (
                f"正文来自模型，已按当前情境补齐 {self.fallback_count} 个选项。"
                if self.fallback_count
                else "正文来自模型，已将超限的选项数值调整到可用范围。"
            )
            summary = "已保留正文并调整选项"
        else:
            reason = "The model wrote the story. "
            if self.fallback_count:
                count = (
                    "one choice" if self.fallback_count == 1 else f"{self.fallback_count} choices"
                )
                reason += f"The game filled in {count} based on the scene."
            else:
                reason += "The game adjusted an out-of-range choice effect."
            summary = "Story retained, choices adjusted"
        return StoryDeliveryNotice(
            summary=summary, reason=reason, attempts_used=attempts_used, retryable=False
        )


def deliver_approved_round(
    story: str,
    *,
    option_generator: Optional[OptionGenerator],
    player_state: dict[str, Any],
    character_settings: Optional[dict[str, Any]],
    available_people: list[str],
    language: str,
    history_prefix: Optional[str],
    generation_tracker: Optional[GenerationCallTracker],
    operation_id: str,
    attempts_used: int,
    status_callback: Optional[Callable[[Any], None]],
) -> GameEvent:
    recovery = RoundOptionRecovery(story, language, character_settings, available_people)

    def request_options(generator: OptionGenerator) -> GameEvent:
        if status_callback:
            try:
                status_callback("generating_options")
            except GenerationBudgetError:
                raise
            except Exception as error:
                # A disconnected status listener does not own the delivery decision.
                emit_diagnostic(
                    "story_generation",
                    phase="options",
                    outcome="warning",
                    error=error,
                    game_id=player_state.get("game_id"),
                    operation_id=operation_id,
                    reason="option_status_unavailable",
                )
        return generator.generate_options_only(
            story_description=story,
            player_state=player_state,
            character_settings=character_settings,
            language=language,
            history_prefix=history_prefix,
            generation_tracker=generation_tracker,
            recovery=recovery,
        )

    try:
        if option_generator is None:
            raise ValueError("Round option generator is unavailable")
        try:
            event = request_options(option_generator)
        except GenerationBudgetError as error:
            recovery.record_error(error)
            event = OptionGenerator.complete_option_event(
                [],
                story_description=story,
                player_state=player_state,
                language=language,
                recovery=recovery,
            )
        if (
            event.event_description != story
            or len(event.options) != resolve_display_budget(language).option_count
        ):
            raise ValueError("Options do not complete the approved story")
        repaired = False
        for option in event.options:
            for key in RESOURCE_EFFECT_KEYS:
                delta = option.effects.get(key, 0)
                if abs(delta) > RESOURCE_EFFECT_LIMIT:
                    option.effects[key] = 20 if delta > 0 else -20
                    repaired = True
        option_generator.ensure_options_consistency(event, story, available_people, language)
    except Exception as error:
        emit_diagnostic(
            "story_validation",
            phase="options",
            outcome="failed",
            error=error,
            game_id=player_state.get("game_id"),
            operation_id=operation_id,
            attempt=attempts_used,
            reason="option_unplayable",
            persisted=False,
        )
        raise StoryGenerationFailure(
            "Unable to complete the approved story with valid options",
            failure_code=GenerationFailureCode.INVALID_STORY_STRUCTURE,
            attempts_used=attempts_used,
        ) from error
    if repaired:
        recovery.reasons.insert(0, "option_effect_range")
    if repaired or recovery.fallback_count:
        event.delivery_notice = recovery.notice(attempts_used)
    emit_diagnostic(
        "story_validation",
        phase="options",
        outcome="repaired" if recovery.reasons else "passed",
        game_id=player_state.get("game_id"),
        operation_id=operation_id,
        attempt=attempts_used,
        reason=recovery.reasons[-1] if recovery.reasons else None,
        finding_codes=list(dict.fromkeys(recovery.reasons)),
        count=recovery.fallback_count,
        used_fallback=bool(recovery.fallback_count),
    )
    return event
