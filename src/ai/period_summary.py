"""Preserve the original scope of claims and corrections in settled summaries."""

from src.ai.budgets import InformationBudget, measure_narrative_length
from src.ai.professional_risk import find_unsafe_professional_claims, guarded_summary_units
from src.ai.summary_quality import usable_summary


def _verified_units(text: str) -> list[str]:
    # Missing punctuation may be a cut-off negation. Never complete it here.
    if not text or not usable_summary(text):
        return []
    parts = []
    for chunk, changed, _ in guarded_summary_units(text):
        part = chunk.strip()
        if not part:
            continue
        end = part.rstrip("”’」』\"'")
        if changed or not end.endswith(("。", "！", "？", ".", "!", "?")) or end.endswith("..."):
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

    parts = _verified_units(text)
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


def recover_period(
    original: str, corrected: str, budget: InformationBudget,
) -> str:
    """Only use this draft, never substitute a choice, past scene or recorded outcome."""
    if not usable_summary(corrected) or find_unsafe_professional_claims(corrected):
        return ""
    language = "zh" if budget.unit == "characters" else "en"
    if measure_narrative_length(corrected, language) <= budget.compression_threshold:
        return corrected
    # Even a safety edit may share a sentence with a refusal or a quotation.
    # Never drop a sentence to fit the added qualification.
    if original != corrected:
        return ""
    return _compact_duplicates(corrected, budget)
