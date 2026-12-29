"""Repair lossy period summaries with intact, settled evidence from the same period."""

from typing import Any, NamedTuple

from src.ai.budgets import InformationBudget, measure_narrative_length
from src.ai.professional_risk import find_unsafe_professional_claims, guarded_summary_units
from src.ai.summary_quality import usable_summary
from src.services.life_history import weekly_originals


class PeriodSource(NamedTuple):
    # Only these two fields can certify surviving prose after a safety edit.
    event: str = ""
    outcome: str = ""
    # The full period informs omissions, never reconstruction or rewards.
    context: tuple[tuple[str, str, str], ...] = ()


def weekly_source(rounds: list[dict[str, Any]]) -> PeriodSource:
    if not rounds or rounds[-1].get("status", "committed") != "committed":
        return PeriodSource()
    context = tuple(weekly_originals(row) for row in rounds)
    event, outcome, choice = context[-1]
    if rounds[-1].get("transition_text") or (choice and not outcome):
        return PeriodSource(context=context)
    return PeriodSource(event, outcome, context)


def monthly_source(stories: list[str], decisions: list[dict[str, Any]]) -> PeriodSource:
    if not stories or not all(isinstance(story, str) for story in stories):
        return PeriodSource()
    if decisions and len(stories) != len(decisions):
        return PeriodSource()
    episodes = []
    for index, story in enumerate(stories):
        row = decisions[index] if decisions else {}
        _, recorded, choice = weekly_originals(row)
        outcome = recorded if story.endswith(recorded) else ""
        event = story[:-len(outcome)].rstrip() if outcome else story
        episodes.append((event, recorded, choice))
    context = tuple(episodes)
    # A transition may be the same bridge for very different decisions.
    if row.get("transition_text") or row.get("status", "committed") != "committed":
        return PeriodSource(context=context)
    if choice and not outcome:
        return PeriodSource(context=context)
    return PeriodSource("" if row.get("_summary_only") else event, outcome, context)


def _verified_units(text: str, *, ordinary: bool = False) -> list[str]:
    # Missing punctuation may be a cut-off negation. Never complete it here.
    if not text or not usable_summary(text):
        return []
    parts = []
    for chunk, changed, guarantee in guarded_summary_units(text):
        part = chunk.strip()
        if not part:
            continue
        end = part.rstrip("”’」』\"'")
        if changed or (guarantee and not ordinary) or not end.endswith(("。", "！", "？", ".", "!", "?")) or end.endswith("..."):
            return []
        parts.append(part)
    return parts


def _protected_units(parts: list[str], source: PeriodSource) -> tuple[set[int], set[int], set[int]]:
    """Protect the current exchange and prefer omitting older episodes as a unit."""
    protected: set[int] = set()
    supported: set[int] = set()
    boundaries: set[int] = set()
    for index, (event, outcome, choice) in enumerate(source.context):
        represented = []
        for i, part in enumerate(parts):
            if part in event:
                represented.append(i)
                supported.add(i)
            if part in outcome or (choice and choice in part):
                protected.update((i - 1, i))
        # Older events can cover the entire summary. Avoid cutting between
        # their closing lines, but allow a complete earlier episode to go.
        if index == len(source.context) - 1:
            protected.update(represented[-2:])
        elif represented:
            boundaries.update(represented[-2:])
    return protected, supported, boundaries


def _ordinary_excerpt(text: str, budget: InformationBudget, source: PeriodSource) -> str:
    """Remove the smallest interior span outside the recorded action and its context."""
    language = "zh" if budget.unit == "characters" else "en"
    marker = "……" if language == "zh" else " … "
    total = measure_narrative_length(text, language)
    excess = total + measure_narrative_length(marker, language) - budget.compression_threshold
    if excess <= 0 or find_unsafe_professional_claims(text):
        return ""

    parts = _verified_units(text, ordinary=True)
    sizes = [measure_narrative_length(part, language) for part in parts]
    starts: list[int] = []
    ends: list[int] = []
    for part in parts:
        offset = text.find(part, ends[-1] if ends else 0)
        if offset < 0:
            return ""
        starts.append(offset)
        ends.append(offset + len(part))

    # Each window removes only whole interior units. Prefer repeated lines,
    # then unsupported details to a recorded event. Slice the original so
    # quotations, punctuation and newlines outside the omission are unchanged.
    protected, supported, boundaries = _protected_units(parts, source)
    left = 1
    removed = novel = recorded = 0
    candidates = []
    for right in range(1, len(parts) - 1):
        if right in protected:
            left, removed, novel, recorded = right + 1, 0, 0, 0
            continue
        removed += sizes[right]
        novel += parts[right] != parts[right - 1]
        recorded += right in supported
        while left < right and removed - sizes[left] >= excess:
            removed -= sizes[left]
            novel -= parts[left] != parts[left - 1]
            recorded -= left in supported
            left += 1
        if excess <= removed <= total - budget.target_min:
            # Prefer a cut that leaves the recorded turn intact.
            splits = int(left in boundaries) + int(right in boundaries)
            candidates.append((novel, splits, recorded, removed, abs(left + right + 1 - len(parts)), left, right))
    if not candidates:
        return ""
    *_, left, right = min(candidates)
    candidate = text[:ends[left - 1]] + marker + text[starts[right + 1]:]
    if (measure_narrative_length(candidate, language) > budget.compression_threshold
            or not usable_summary(candidate) or find_unsafe_professional_claims(candidate)):
        return ""
    return candidate


def recover_period(
    text: str, budget: InformationBudget, source: PeriodSource,
) -> tuple[str, bool]:
    """Never turn detached dialogue into an outcome or award a replacement excerpt."""
    language = "zh" if budget.unit == "characters" else "en"
    join = ("" if language == "zh" else " ").join
    excerpt = _ordinary_excerpt(text, budget, source)
    if excerpt:
        return excerpt, False
    verified = _verified_units(source.outcome or source.event)
    if not verified:
        return "", False
    ordinary: list[str] = []
    ending: list[str] = []
    unresolved = False
    for raw, changed, guarantee in guarded_summary_units(text):
        unresolved |= guarantee
        if changed or guarantee:
            ending.clear()
        elif raw.strip():
            ordinary.append(raw.strip())
            ending.append(raw.strip())

    # All retained units exactly reproduce one confirmed outcome, including
    # any attribution and reversal. A prior abstract or transition never qualifies.
    exact = bool(source.outcome) and ordinary == verified
    choice = source.context[-1][2] if source.context else ""
    confirmed = bool(choice and source.outcome and choice.strip() == source.outcome.strip())
    if unresolved and source.outcome and not confirmed:
        event = _verified_units(source.event)
        if ordinary[-len(verified):] != verified:
            return "", False
        if not event:
            if not (exact and text.startswith(source.outcome)
                    and measure_narrative_length(source.outcome, language) >= budget.target_min):
                return "", False
            retained = ordinary
        elif ordinary != ending and not exact and ordinary != event + verified:
            # Never move a decision across an omitted statement.
            return "", False
        else:
            # An unrelated lead from this or a different day is not evidence
            # of who spoke. Keep the complete recorded event and response
            # together. Do not crop a detached command out of a long scene.
            retained = event + verified
            if measure_narrative_length(join(retained), language) > budget.compression_threshold:
                return "", False
    elif exact:
        retained = ordinary
    elif source.outcome:
        # Prioritize the entire ending over any amount of preceding narrative.
        # Across an omitted claim the earlier statements must agree too. A
        # later matching line cannot by itself supersede an earlier refusal.
        if ending[-len(verified):] != verified:
            return "", False
        if ordinary != ending and ordinary != _verified_units(source.event) + verified:
            return "", False
        # Preserve the surrounding attribution when removing a leading
        # guarantee. A recorded continuation may itself quote an order.
        retained = ordinary
    else:
        # Without a separate follow-up, a single unbroken ending must already
        # be the end of the recorded episode. Never drop earlier ordinary prose.
        if not ending or ordinary != ending or ending != verified:
            return "", False
        retained = ending

    candidate = join(retained)
    if not usable_summary(candidate) or find_unsafe_professional_claims(candidate):
        return "", False
    if measure_narrative_length(candidate, language) > budget.compression_threshold:
        return _ordinary_excerpt(candidate, budget, source), False
    return candidate, exact and not source.event and not choice and not unresolved
