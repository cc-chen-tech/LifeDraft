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
    custom: bool = False


def weekly_source(rounds: list[dict[str, Any]]) -> PeriodSource:
    if not rounds or rounds[-1].get("status", "committed") != "committed":
        return PeriodSource()
    context = tuple(weekly_originals(row) for row in rounds)
    event, outcome, choice = context[-1]
    if rounds[-1].get("transition_text") or (choice and not outcome):
        return PeriodSource(context=context)
    return PeriodSource(event, outcome, context, bool(rounds[-1].get("is_custom")))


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
    return PeriodSource("" if row.get("_summary_only") else event, outcome, context, bool(row.get("is_custom")))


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
    joined: set[int] = set()
    for index, (event, outcome, choice) in enumerate(source.context):
        represented = []
        for i, part in enumerate(parts):
            if part in event:
                represented.append(i)
                supported.add(i)
            if part in outcome or (choice and choice in part):
                protected.update((i - 1, i))
        # A quoted command can follow a refusal anywhere in the scene.
        # Keep adjacent distinct lines of *each* source scene together.
        if index == len(source.context) - 1:
            protected.update(represented[-2:])
        for a, b in zip(represented, represented[1:]):
            if a + 1 == b:
                joined.add(b)
    # A paraphrased exchange bracketed by verified events does not gain
    # independent sentence boundaries just because the wording changed.
    if supported:
        for i in range(min(supported) + 1, max(supported)):
            if i not in supported and i - 1 not in supported:
                joined.add(i)
    return protected, supported, joined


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

    # A repeated sentence is not an episode boundary. Omit only
    # additional copies, never its introduction or the first occurrence.
    duplicate_start = 0
    duplicate_weight = 0
    for i in range(1, len(parts)):
        if parts[i] != parts[i - 1]:
            duplicate_start, duplicate_weight = i, 0
            continue
        duplicate_weight += sizes[i]
        # A trailing omission does not insert the interior marker.
        required = excess if i + 1 < len(parts) else total - budget.compression_threshold
        if duplicate_weight >= required:
            following = text[starts[i + 1]:] if i + 1 < len(parts) else ""
            reduced = text[:ends[duplicate_start]] + (marker + following if following else "")
            if (budget.target_min <= measure_narrative_length(reduced, language) <= budget.compression_threshold
                    and usable_summary(reduced) and not find_unsafe_professional_claims(reduced)):
                return reduced
            break

    # Each possible cut is a boundary *between* atomic groups. Removing
    # a claim without its correction must never be a cheaper option.
    protected, supported, joined = _protected_units(parts, source)
    edges = [i for i in range(len(parts) + 1) if i not in joined]
    # Prefix counts keep long sequences of short lines linear even when
    # every possible omission must cover hundreds of sentences.
    weights = [0]
    novelty = [0]
    evidence = [0]
    for j, size in enumerate(sizes):
        weights.append(weights[-1] + size)
        novelty.append(novelty[-1] + int(j == 0 or parts[j] != parts[j - 1]))
        evidence.append(evidence[-1] + int(j in supported))
    left = 1
    candidates = []
    for i in range(1, len(edges) - 2):
        begin, end = edges[i], edges[i + 1]
        if any(j in protected for j in range(begin, end)):
            left = i + 1
            continue
        while left < i and weights[end] - weights[edges[left + 1]] >= excess:
            left += 1
        start = edges[left]
        removed = weights[end] - weights[start]
        if excess <= removed <= total - budget.target_min:
            candidates.append((
                novelty[end] - novelty[start], evidence[end] - evidence[start],
                removed, abs(start + end - len(parts)), start, end - 1,
            ))
    if not candidates:
        # Starting later is safe only at a proven episode boundary. A
        # match on either side of a cut can come from the very same record.
        if len(source.context) < 2 or not source.event or source.custom:
            return ""
        event = _verified_units(source.event)
        outcome = _verified_units(source.outcome)
        if not event or not outcome:
            return ""
        split = len(parts) - len(event) - len(outcome)
        if (split <= 0 or split not in edges or parts[split:] != event + outcome
                or any(i in protected for i in range(split))):
            return ""
        older = source.context[-2][0]
        if parts[:split] != _verified_units(older):
            return ""
        suffix = text[starts[split]:]
        if (measure_narrative_length(suffix, language) > budget.compression_threshold
                or not usable_summary(suffix) or find_unsafe_professional_claims(suffix)):
            return ""
        return suffix
    *_, left, right = min(candidates)
    candidate = text[:ends[left - 1]] + marker + text[starts[right + 1]:]
    if (measure_narrative_length(candidate, language) > budget.compression_threshold
            or not usable_summary(candidate) or find_unsafe_professional_claims(candidate)):
        return ""
    return candidate


def _exchange(event: list[str], choice: str, outcome: str, language: str) -> list[str]:
    """Bind an independently recorded, complete response to its intended context."""
    from src.ai.narrative_body import is_plain_narrative
    from src.ai.quick_validator import quick_validate_story

    if any(c in choice + outcome for c in '「」“”\\<>\r\n'):
        return []
    if not (is_plain_narrative(choice) and usable_summary(choice)
            and quick_validate_story(choice, language=language).passed):
        return []
    if language == "zh":
        return [*event, f"当时的打算是「{choice}」。", f"后续原文写道「{outcome}」"]
    return [*event, f"The intention was “{choice}”.", f"The account reads “{outcome}”"]


def recover_period(
    text: str, budget: InformationBudget, source: PeriodSource, *, corrected: str,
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
    confirmed = bool(not source.custom and choice and source.outcome and choice.strip() == source.outcome.strip())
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
            # Never turn a verbatim continuation into an assertion by
            # removing its framing. A choice records intent, not an action.
            # Keep the two roles explicit instead of guessing who signed.
            retained = event + verified
            if measure_narrative_length(join(retained), language) > budget.compression_threshold:
                return "", False
            if choice and (source.custom or choice.strip() != source.event.strip() or ordinary != retained):
                # The omitted line may explain that the recorded outcome
                # was fictional. Keep that entire account when a local safety
                # correction succeeded and both original passages agree.
                if (ordinary == retained and corrected and usable_summary(corrected)
                        and not find_unsafe_professional_claims(corrected)
                        and not (source.custom and choice in corrected)
                        and measure_narrative_length(corrected, language) <= budget.compression_threshold):
                    return corrected, False
                if source.custom:
                    return "", False
                retained = _exchange(event, choice, source.outcome, language)
                if not retained or measure_narrative_length(join(retained), language) > budget.compression_threshold:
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
