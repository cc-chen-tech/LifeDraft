"""Bounded edits for complete generated prose, separate from cut recovery."""

from typing import Callable, Optional

from src.ai.budgets import (
    GenerationCallTracker,
    GenerationOperation,
    NarrativeBudget,
    length_correction,
)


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


def generate_bounded_prose(
    prompt: str,
    tracker: GenerationCallTracker,
    generate: Callable[[str], str],
    *,
    status_callback: Optional[Callable[[str], None]] = None,
) -> str:
    """Keep edits, provider retries and continuations on the original tracker."""
    budget = tracker.budget
    story = generate(prompt)
    # A whole chapter can be condensed again. Limit other operations to
    # one edit to protect the visible opening, selected passage or choice.
    whole_chapter = budget.operation == GenerationOperation.REGENERATE
    edits = budget.prose_call_limit - tracker.prose_calls if whole_chapter else 1
    for edit_index in range(edits):
        correction = draft_correction(story, budget)
        if not correction:
            return story
        # A previous edit may have needed additional recovery requests.
        if tracker.prose_calls >= budget.prose_call_limit:
            break
        if status_callback:
            status_callback("retry")
        if budget.language == "zh":
            edit = f"\n\n【待精简的草稿】\n{story}\n【草稿结束】\n{correction}仅返回修订后的完整正文。"
        else:
            edit = (
                f"\n\n[Draft to shorten]\n{story}\n[End draft]\n{correction}"
                " Return only the complete revised story."
            )
        if edit_index:
            # Whole-chapter retries can otherwise copy the same long dialogue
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
        revised = generate(prompt + edit)
        if revised == story:
            break
        story = revised
    check_prose_limit(story, budget)
    return story
