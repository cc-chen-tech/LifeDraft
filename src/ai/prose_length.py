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
from src.observability.diagnostics import emit_diagnostic
from src.observability.story_policy_shadow import observe_story
from src.observability.story_delivery import note_overlength


class StoryTooLongError(ValueError):
    """The revised draft still exceeds the product limit."""


def check_prose_limit(story: str, budget: NarrativeBudget) -> None:
    correction = length_correction(story, budget)
    if correction:
        raise StoryTooLongError(f"story_too_long. {correction}")


def draft_correction(story: str, budget: NarrativeBudget) -> str:
    """Rebuild overlong scenes from their plot, never restructure a selected edit."""
    correction = length_correction(story, budget)
    if not correction or budget.operation == GenerationOperation.REWRITE:
        return correction
    if budget.listening:
        return (
            correction + "\n保留今天的核心行动、回应、后果和原定结尾。"
            "先合并多次问答中相同的意思，把准备、赶路和反复摆弄物件的动作一笔带过。"
            "在冲突发生处保留有决定作用的原话，余下的转述。"
            "核对谁亲手做了什么、先决条件、时间与物品去向。不要把提议改成事实。"
            "按语意自然分段，段落间留空行。"
        )
    # A per-paragraph goal discourages copying the entire draft a line at a time.
    per_paragraph = budget.length.revision_target // 4
    if budget.language == "zh":
        return (
            correction
            + f"\n【短版重写】把草稿当作情节提纲，重写成四个自然段，每段约{per_paragraph}字，含对白。"
            "首段直接写行动，中间两段写关键变化，末段写原定结尾。"
            "除必须原样保留的内容外，首句换一种写法，整段删去支线，合并次要对白。"
            "保留必要事实、选择及其后果。无标题、编号或说明。"
        )
    return (
        correction
        + "\nUse the draft only as plot notes. Write a shorter version in four compact paragraphs "
        f"of about {per_paragraph} words each, including any fixed opening. "
        "Keep required facts, actions, choices and the ending. Omit entire minor incidents and "
        "condense the dialogue. Write fresh sentences except where exact wording is required. "
        "No heading or labels."
    )


def replacement_length_hint(
    bounds: tuple[str, str], passage: str, budget: NarrativeBudget, *, retry: bool = False
) -> str:
    """Give the model the space it actually controls. The assembled text remains authoritative."""
    remaining = budget.length.target_max - sum(
        measure_narrative_length(edge, budget.language) for edge in bounds
    )
    length = measure_narrative_length(passage, budget.language)
    # Leave room for counting error without encouraging a tiny selection to grow
    # to fill a chapter's entire margin.
    aim = max(1, min(remaining * 3 // 4, length + length // 2))
    if budget.language == "zh":
        if remaining < 1:
            # Whitespace-only edits are invalid, so no possible replacement can fit.
            raise StoryTooLongError("story_too_long: no space for a replacement")
        if retry:
            return f"上次选区{length}字，过长。替换文字最多{remaining}字，请只保留用户要求的关键细节。"
        return f"替换文字建议{aim}字左右，最多{remaining}字，含标点，空白和标签不计。"
    # Selections may split an English word or include punctuation only. Avoid
    # deciding feasibility from the counts of disconnected pieces.
    if remaining <= 0:
        return f"Do not add words. The assembled text must fit in {budget.length.target_max} words."

    def words(count: int) -> str:
        return f"{count} word" if count == 1 else f"{count} words"

    if retry:
        return f"The previous replacement used {words(length)}. Condense it to at most {words(remaining)}."
    return (
        f"Aim for {words(aim)} in the replacement. Use at most {words(remaining)}, "
        "excluding the tags."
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
        output = (
            "保持原要求的改写范围与输出格式。"
            if budget.operation == GenerationOperation.REWRITE else "仅返回修订后的完整正文。"
        )
        edit = f"\n\n【待精简的草稿】\n{story}\n【草稿结束】\n{correction}{output}"
    else:
        output = (
            "Keep the requested edit scope and output format."
            if budget.operation == GenerationOperation.REWRITE else "Return only the complete revised story."
        )
        edit = f"\n\n[Draft to shorten]\n{story}\n[End draft]\n{correction} {output}"
    if budget.listening and correction:
        if budget.operation != GenerationOperation.REWRITE:
            edit += "\n删并重复的对白、回忆和旁支，保持当前场面的因果、已展示的开头和结尾。段落间留空行。"
        return edit
    if edit_index and correction:
        # Repeat requests can otherwise copy the same long dialogue
        # into fewer paragraphs without reducing the measured length.
        edit += (
            "\n[MUST] 上次按原文删改仍然超长。请写一版新故事，禁止依次复述原文。"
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


def notify_prose_retry(
    tracker: Optional[GenerationCallTracker],
    status_callback: Optional[Callable[[str], None]],
    *,
    include_retrying: bool = False,
) -> None:
    """A retry clears subscriber state. Check capacity without charging a call."""
    if status_callback is None:
        return
    phases = ("retrying", "retry") if include_retrying else ("retry",)
    for phase in phases:
        # The subscriber may block between the progress and reset messages.
        if tracker is not None:
            tracker.assert_available("prose")
        status_callback(phase)


def generate_bounded_prose(
    prompt: str,
    tracker: GenerationCallTracker,
    generate: Callable[[str], str],
    *,
    status_callback: Optional[Callable[[str], None]] = None,
    opening_preview: Optional[Callable[[], str]] = None,
    selection: Optional[tuple[str, str]] = None,
    shadow_owner: Optional[object] = None,
) -> str:
    """Keep edits, provider retries and continuations on the original tracker."""
    budget = tracker.budget
    story = generate(prompt)
    # The first stream establishes the immutable prefix. No revision may
    # publish a replacement prefix, even if the new draft fits exactly.
    opening = budget.kind == NarrativeKind.OPENING
    preview = opening_preview() if opening and opening_preview else ""
    whole_chapter = budget.operation == GenerationOperation.REGENERATE
    # Keep selected passages and choices on their single-edit policy.
    edits = budget.prose_call_limit - tracker.prose_calls if opening or whole_chapter else 1
    for edit_index in range(edits + 1):
        correction = draft_correction(story, budget)
        changed = not story.startswith(preview)
        if not correction and not changed:
            return story
        if shadow_owner is not None:
            observe_story(
                story, entry="opening" if opening else (
                    "choice" if budget.kind == NarrativeKind.CONTINUATION else
                    "selection" if selection is not None else budget.operation.value
                ),
                phase="length", old_action="reject", language=budget.language, owner=shadow_owner,
                budget=budget, protected_prefix=preview,
            )
        if correction and (
            budget.operation == GenerationOperation.REWRITE or budget.kind == NarrativeKind.CONTINUATION
        ):
            note_overlength()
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
        if selection is not None:
            prefix, suffix = selection
            passage = story[len(prefix):len(story) - len(suffix)]
            hint = replacement_length_hint(selection, passage, budget, retry=True)
            edit = (
                f"\n\n【上次替换文字】\n{passage}\n{correction}{hint}仅返回 <replacement>精简后的选区</replacement>。"
                if budget.language == "zh" else
                f"\n\n[Previous replacement]\n{passage}\n{correction} {hint} Return only <replacement>shorter passage</replacement>."
            )
        else:
            edit = _revision_instructions(
                story, correction, preview, budget, edit_index,
                last_edit=tracker.prose_calls + 1 == budget.prose_call_limit,
            )
        notify_prose_retry(tracker, status_callback)
        revised = generate(prompt + edit)
        # After a copied first edit the next opening prompt changes strategy.
        # Stop if that still yields the same invalid text.
        if revised == story and (not opening or edit_index > 0):
            break
        story = revised
    check_prose_limit(story, budget)
    if not story.startswith(preview):
        raise ValueError("Opening revision changed the visible preview")
    return story
