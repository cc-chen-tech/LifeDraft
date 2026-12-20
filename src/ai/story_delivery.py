"""The transition between draft review and a bounded local edit."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

from src.ai.budgets import GenerationCallTracker, length_correction
from src.ai.local_prose_repair import local_repair
from src.ai.narrative_evidence import strip_delivery_artifacts
from src.ai.story_validation import DeliveryAction, FindingSeverity, ValidationFinding, findings_from_legacy
from src.ai.text_quality import INTERNAL_STATE_PATTERNS, normalize_generated_story
from src.ai.truncation_recovery import AIResponseTruncatedError
from src.observability.diagnostics import emit_diagnostic
from src.observability.story_delivery import note_action, note_draft

if TYPE_CHECKING:
    from src.ai.quick_validator import QuickValidationResult


def normalize_provider_draft(text: str, *, language: str) -> str:
    """Preserve the source of a state-record deletion before draft registration.

    Callers register the normalized candidate as usual. Formatting punctuation
    and paragraphs is not a local edit. A replacement fragment is not a draft.
    """
    normalized = normalize_generated_story(text, language=language)
    if text != normalized and any(pattern.search(text) for pattern in INTERNAL_STATE_PATTERNS):
        note_draft(text)
        note_action("rejected")
        note_action("local_edit")
    return normalized


def check_round_draft(
    story: str,
    *,
    player_state: dict[str, Any],
    character_settings: Optional[dict[str, Any]],
    language: str,
    available_people: list[str],
    required_people: Optional[list[str]] = None,
) -> QuickValidationResult:
    """Use the same hard constraints on regular, scheduled and resumed rounds."""
    from src.ai.daily_opening import split_daily_opening_issues, validate_daily_first_opening
    from src.ai.quick_validator import quick_validate_story

    result = quick_validate_story(
        story_text=story, character_settings=character_settings, language=language,
        available_people=available_people, required_people=required_people,
    )
    hard, warnings = split_daily_opening_issues(
        validate_daily_first_opening(story, player_state, character_settings, language)
    )
    result.issues.extend(hard)
    result.warnings.extend(warnings)
    if hard:
        result.passed = False
    result.findings = findings_from_legacy(
        issues=result.issues, warnings=result.warnings, source="quick_validator"
    )
    return result


def daily_fact_conflicts(story: str, player_state: Any) -> list[ValidationFinding]:
    """Apply the same authoritative ledger to edited prose, without a model call."""
    from src.game.world_constraint_freshness import build_validation_world_model

    # World-model construction can initialize missing ledger fields. It must
    # not mutate the saved state or the snapshot used for transaction rollback.
    view = build_validation_world_model(player_state.model_copy(deep=True))
    ledger = view.world_model.continuity_ledger
    result = ledger.validate_story(
        story, date_info=player_state.get_game_date_info(), week=player_state.week,
        round_number=player_state.current_round,
    )
    if not result.passed:
        note_action("rejected")
        emit_diagnostic("story_validation", phase="continuity", outcome="rejected",
                        finding_codes=[issue.code for issue in result.issues])
    return [
        ValidationFinding(code=issue.code, severity=FindingSeverity.HARD, confidence=1.0,
                          source="continuity_ledger", message=issue.message)
        for issue in result.issues
    ]


def respects_daily_facts(story: str, player_state: Any) -> bool:
    return not daily_fact_conflicts(story, player_state)


def review_prose(
    story: str, *,
    check: Callable[[str], QuickValidationResult],
    language: str,
    tracker: Optional[GenerationCallTracker],
    replace: Optional[Callable[[str], str]],
    protected_prefix: str = "",
) -> tuple[str, QuickValidationResult]:
    """Preserve the first draft unless all blockers have a safe editing scope.

    The caller owns the call allowance, deadline and all subsequent checks.
    A failed edit must not become the input to the original recovery path.
    """
    cleaned = strip_delivery_artifacts(story)
    if cleaned != story and cleaned.startswith(protected_prefix):
        note_action("rejected")
        note_action("local_edit")
        story = cleaned
        note_draft(story)
    result = check(story)
    if result.warnings:
        note_action("advisory")
        emit_diagnostic("story_validation", phase="delivery", outcome="warning",
                        finding_codes=[f.code for f in result.findings if f.action == DeliveryAction.WARN])
    if result.passed:
        return story, result

    note_action("rejected")
    located = {code for _, _, code in result.repair_spans}
    if not located or not result.hard_findings or any(
        f.action != DeliveryAction.LOCAL_EDIT or f.code not in located for f in result.hard_findings
    ):
        return story, result
    if tracker is not None:
        if length_correction(story, tracker.budget):
            return story, result
        if tracker.prose_calls >= tracker.budget.prose_call_limit:
            replace = None

    def once(prompt: str) -> str:
        assert replace is not None
        if tracker is not None:
            tracker.local_edit_attempted = True
        try:
            return replace(prompt)
        except (ValueError, AIResponseTruncatedError):
            # A malformed or cut fragment is not a replacement. The caller
            # still owns the budget and the original, specific rejection.
            return ""

    can_edit = replace is not None and (tracker is None or not tracker.local_edit_attempted)
    edited = local_repair(
        story, spans=result.repair_spans, language=language, replace=once if can_edit else None,
        protected_prefix=protected_prefix,
    )
    if not edited or edited == story or not edited.startswith(protected_prefix):
        return story, result
    if tracker is not None and length_correction(edited, tracker.budget):
        return story, result
    checked = check(edited)
    if not checked.passed:
        return story, result

    note_action("local_edit")
    note_draft(edited)
    emit_diagnostic("story_validation", phase="local_edit", outcome="passed",
                    finding_codes=sorted(located))
    return edited, checked


def editor_instructions(language: str, settings: Optional[dict[str, Any]]) -> str:
    """Only send the setting required for the local edit, never a full prompt."""
    era = (settings or {}).get("era") or {}
    if isinstance(era, dict):
        era = era.get("era_description") or era.get("era_name") or era.get("year") or ""
    if language == "zh":
        return f"你是小说校对。时代设定为「{str(era)[:120]}」。仅返回修改后的目标句，保留人物、事实和语气。"
    return f"Edit only the target sentence. Setting: {str(era)[:120]}. Preserve characters, facts and voice."
