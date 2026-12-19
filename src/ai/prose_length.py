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
    for _ in range(edits):
        correction = length_correction(story, budget)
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
        revised = generate(prompt + edit)
        if revised == story:
            break
        story = revised
    check_prose_limit(story, budget)
    return story
