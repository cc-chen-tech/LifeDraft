"""One bounded edit for complete generated prose, separate from cut recovery."""

from typing import Callable, Optional

from src.ai.budgets import NarrativeBudget, length_correction


class StoryTooLongError(ValueError):
    """The revised draft still exceeds the product limit."""


def check_prose_limit(story: str, budget: NarrativeBudget) -> None:
    correction = length_correction(story, budget)
    if correction:
        raise StoryTooLongError(f"story_too_long. {correction}")


def generate_bounded_prose(
    prompt: str,
    budget: NarrativeBudget,
    generate: Callable[[str], str],
    *,
    status_callback: Optional[Callable[[str], None]] = None,
) -> str:
    """The caller owns the same tracker and deadline for both calls."""
    story = generate(prompt)
    correction = length_correction(story, budget)
    if not correction:
        return story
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
    check_prose_limit(revised, budget)
    return revised
