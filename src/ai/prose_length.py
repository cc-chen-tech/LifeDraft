"""Bounded edits for complete generated prose, separate from cut recovery."""

from typing import Callable, Optional

from src.ai.budgets import (
    GenerationCallTracker,
    GenerationOperation,
    NarrativeBudget,
    NarrativeKind,
    length_correction,
    measure_narrative_length,
)
from src.ai.text_quality import has_prose
from src.observability.diagnostics import emit_diagnostic
from src.observability.story_delivery import note_action, note_draft


class StoryTooLongError(ValueError):
    """The revised draft still exceeds the product limit."""


def check_prose_limit(story: str, budget: NarrativeBudget) -> None:
    correction = length_correction(story, budget)
    if correction:
        raise StoryTooLongError(f"story_too_long. {correction}")


def draft_correction(story: str, budget: NarrativeBudget) -> str:
    """Shorten the current draft. Preserve unaffected sentences and the ending."""
    correction = length_correction(story, budget)
    if not correction or budget.operation == GenerationOperation.REWRITE:
        return correction
    per_paragraph = budget.length.revision_target // 4
    if budget.language == "zh":
        return (
            correction
            + "\n精简这份原稿。优先删去重复叙述、次要支线和重复对白。"
            "保留原有开头、关键句、选择及其后果，沿用原定结尾。"
            f"若需合并段落，可按四个自然段、每段约{per_paragraph}字分配篇幅。"
            "不另起故事，不加标题或说明。"
        )
    return (
        correction
        + "\nShorten this draft by deleting repetition, minor incidents and redundant dialogue. "
        "Keep the opening, key sentences, choices, consequences and ending. "
        f"If needed, merge into four compact paragraphs of about {per_paragraph} words each. "
        "Do not invent a new story or add headings or commentary."
    )


def _revision_instructions(
    story: str, correction: str, preview: str, budget: NarrativeBudget, edit_index: int, *, last_edit: bool
) -> str:
    """Send only the latest complete draft and any already displayed prefix."""
    if not correction:
        edit = (
            f"\n\n【待修订的草稿】\n{story}\n【草稿结束】\n上次改动了已展示的开头。保留情节和结尾。"
            if budget.language == "zh" else
            f"\n\n[Draft to revise]\n{story}\n[End draft]\nThe visible opening changed. Preserve the plot and ending."
        )
    elif budget.language == "zh":
        edit = f"\n\n【待精简的草稿】\n{story}\n【草稿结束】\n{correction}仅返回修订后的完整正文。"
    else:
        edit = (
            f"\n\n[Draft to shorten]\n{story}\n[End draft]\n{correction}"
            " Return only the complete revised story."
        )
    if edit_index and correction:
        # Repeat requests can otherwise copy the same long dialogue
        # into fewer paragraphs without reducing the measured length.
        edit += (
            "\n[MUST] 上次按原文删改仍然超长。请继续压缩原稿，保留关键句。"
            "只写一个现场，保留关键行动与原定结尾。对话至多三轮，每人每次只说一句短话，"
            "其余用旁白一笔带过。直接从关键行动开篇，删掉铺垫和支线，每段最多六句。"
            if budget.language == "zh" else
            "\n[MUST] The shorter draft still ran long. Retell one scene starting at the key "
            "action. Keep the original ending. Use at most three brief exchanges, one short "
            "sentence per speaker. Summarize the rest indirectly. Omit side scenes and "
            "preamble. Limit each paragraph to six sentences."
        )
    if preview and correction and last_edit:
        # Length recoveries may leave only one edit for an oversized opening.
        # Count the immutable prefix in the target, including the ending.
        remaining = budget.length.revision_target - measure_narrative_length(preview, budget.language)
        if remaining > 0:
            # A long last paragraph can use up the whole allowance even
            # when the model follows the four-paragraph structure.
            paragraph_limit = budget.length.revision_target // 4
            edit += (
                f"\n保留已展示的开头，后面再写约{remaining}字，含标点和结尾。"
                f"开头之后新写的段落，包括结尾段，每段最多{paragraph_limit}字，最多四句。"
                "聚焦一个场景、一个决定和直接后果。只保留一句关键对白，其余对话用旁白概述。"
                if budget.language == "zh" else
                f"\nAfter the visible opening, write about {remaining} more words including the ending. "
                "After the opening, keep each new paragraph, including the last paragraph, to "
                f"{paragraph_limit} words at most and no more than four sentences. "
                "Focus on one scene, one decision and its consequence. "
                "Keep one key line of dialogue and summarize the rest."
            )
    if preview:
        edit += (
            f"\n开头已展示，必须原样保留以下开头，只修订后文。返回含此开头的全文。\n{preview}"
            if budget.language == "zh" else
            f"\nCopy this visible opening verbatim at the start of the full revision.\n{preview}"
        )
    return edit


def generate_bounded_prose(
    prompt: str,
    tracker: GenerationCallTracker,
    generate: Callable[[str], str],
    *,
    status_callback: Optional[Callable[[str], None]] = None,
    opening_preview: Optional[Callable[[], str]] = None,
    initial_draft: Optional[str] = None,
) -> str:
    """Keep edits, provider retries and continuations on the original tracker."""
    budget = tracker.budget
    first_request = tracker.prose_calls == 0 and initial_draft is None
    story = generate(prompt) if initial_draft is None else initial_draft
    if not has_prose(story) and first_request and tracker.prose_calls < budget.prose_call_limit:
        # There is no draft to rewrite. Keep the original task and deadline.
        if status_callback:
            status_callback("retry")
        story = generate(prompt)
    if not has_prose(story):
        raise ValueError("Empty story output")
    note_draft(story)
    # The first stream establishes the immutable prefix. No revision may
    # publish a replacement prefix, even if the new draft fits exactly.
    opening = budget.kind == NarrativeKind.OPENING
    preview = opening_preview() if opening and opening_preview else ""
    whole_chapter = initial_draft is not None or budget.operation == GenerationOperation.REGENERATE
    # Keep selected passages and choices on their single-edit policy.
    edits = budget.prose_call_limit - tracker.prose_calls if opening or whole_chapter else 1
    for edit_index in range(edits + 1):
        correction = draft_correction(story, budget)
        changed = not story.startswith(preview)
        if not correction and not changed:
            return story
        note_action("rejected")
        if opening:
            codes = ["story_too_long"] if correction else []
            if changed:
                codes.append("opening_preview_changed")
            emit_diagnostic(
                "story_validation", phase="opening", outcome="rejected", finding_codes=codes,
                attempt=edit_index + 1, count=measure_narrative_length(story, budget.language),
            )
        # A previous edit may have needed additional recovery requests.
        if edit_index == edits or tracker.prose_calls >= budget.prose_call_limit:
            break
        if status_callback:
            status_callback("retry")
        edit = _revision_instructions(
            story, correction, preview, budget, edit_index,
            last_edit=tracker.prose_calls + 1 == budget.prose_call_limit,
        )
        note_action("condense" if correction else "full_rewrite")
        revised = generate(prompt + edit)
        if not has_prose(revised):
            raise ValueError("Empty story revision")
        note_draft(revised)
        # After a copied first edit the next opening prompt changes strategy.
        # Stop if that still yields the same invalid text.
        if revised == story and (not opening or edit_index > 0):
            break
        story = revised
    check_prose_limit(story, budget)
    if not story.startswith(preview):
        raise ValueError("Opening revision changed the visible preview")
    return story
