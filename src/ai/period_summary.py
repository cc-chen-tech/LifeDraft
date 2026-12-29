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
    choice: str = ""
    custom: bool = False


def weekly_source(rounds: list[dict[str, Any]]) -> PeriodSource:
    if not rounds or rounds[-1].get("status", "committed") != "committed":
        return PeriodSource()
    event, outcome, choice = weekly_originals(rounds[-1])
    if rounds[-1].get("transition_text") or (choice and not outcome):
        return PeriodSource()
    return PeriodSource(event, outcome, choice, bool(rounds[-1].get("is_custom")))


def monthly_source(stories: list[str], decisions: list[dict[str, Any]]) -> PeriodSource:
    if not stories or not all(isinstance(story, str) for story in stories):
        return PeriodSource()
    if decisions and len(stories) != len(decisions):
        return PeriodSource()
    row = decisions[-1] if decisions else {}
    _, recorded, choice = weekly_originals(row)
    last = stories[-1]
    outcome = recorded if last.endswith(recorded) else ""
    event = last[:-len(outcome)].rstrip() if outcome else last
    # A transition may be the same bridge for very different decisions.
    if row.get("transition_text") or row.get("status", "committed") != "committed":
        return PeriodSource()
    if choice and not outcome:
        return PeriodSource()
    return PeriodSource("" if row.get("_summary_only") else event, outcome, choice, bool(row.get("is_custom")))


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


def _compact_duplicates(text: str, budget: InformationBudget) -> str:
    """A record boundary cannot prove two passages are independent."""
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

    return ""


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
    excerpt = _compact_duplicates(text, budget)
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
    choice = source.choice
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
        return _compact_duplicates(candidate, budget), False
    return candidate, exact and not source.event and not choice and not unresolved
