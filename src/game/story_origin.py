"""Canonical story-origin validation and compatibility projection."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
import re
from typing import Any, Dict, Mapping, Optional, Tuple

from src.game.daily_timeline import build_daily_timeline

_TEXT_FIELDS = ("era_description", "life_stage_description", "world_context")
_ISO_DATE_RE = re.compile(r"(?<!\d)([1-9]\d{3}-\d{1,2}-\d{1,2})(?!\d)")
_ZH_DATE_RE = re.compile(
    r"(?<!\d)([1-9]\d{0,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
_AGE_RE = re.compile(r"(?<!\d)(\d{1,3})\s*岁")
_EXACT_YEAR_RE = re.compile(r"(?<!\d)([1-9]\d{0,3})\s*年(?!代)")
_ZH_DECADE_RE = re.compile(r"(?<!\d)([1-9]\d{2,3})\s*年代")
_EN_DECADE_RE = re.compile(r"(?<!\d)([1-9]\d{2,3})s\b", re.IGNORECASE)
_EN_AGE_RE = re.compile(
    r"\b(?:age(?:d)?\s*[:=]?\s*)?(\d{1,3})\s*(?:years?\s*old|y/?o)\b",
    re.IGNORECASE,
)
_EN_YEAR_RE = re.compile(r"\b(?:in\s+|year\s*[:=]?\s*)([1-9]\d{2,3})\b", re.IGNORECASE)


class StoryOriginRevisionConflict(ValueError):
    """The draft changed after the caller generated its candidate."""


class StoryOriginLocked(ValueError):
    """The first story day already exists, so chronology is immutable."""


def _parse_gregorian_date(value: Any) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_story_origin_date") from exc


def _explicit_date(value: str) -> Optional[date]:
    matches = [
        (match.start(), "iso", match.groups()) for match in _ISO_DATE_RE.finditer(value)
    ]
    matches.extend(
        (match.start(), "zh", match.groups()) for match in _ZH_DATE_RE.finditer(value)
    )
    if matches:
        _position, kind, groups = max(matches, key=lambda item: item[0])
        if kind == "iso":
            return _parse_gregorian_date(groups[0])
        try:
            return date(*(int(part) for part in groups))
        except ValueError as exc:
            raise ValueError("invalid_story_origin_date") from exc
    return None


def _valid_age(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 120:
        raise ValueError("invalid_story_origin_age")
    return value


def _ordered_int_matches(value: str, *patterns: re.Pattern[str]) -> list[int]:
    matches = [
        (match.start(), int(match.group(1)))
        for pattern in patterns
        for match in pattern.finditer(value)
    ]
    return [number for _position, number in sorted(matches)]


def validate_story_origin(
    value: Mapping[str, Any],
    *,
    explicit_constraints: Optional[str] = None,
    allow_text_time_conflict: bool = False,
) -> Dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("invalid_story_origin")

    revision = value.get("revision", 1)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("invalid_story_origin_revision")
    parsed_date = _parse_gregorian_date(value.get("start_date"))
    starting_age = _valid_age(value.get("starting_age"))

    normalized: Dict[str, Any] = {
        "revision": revision,
        "start_date": parsed_date.isoformat(),
        "starting_age": starting_age,
    }
    for field in _TEXT_FIELDS:
        text = str(value.get(field) or "").strip()
        if not text:
            raise ValueError(f"invalid_story_origin_{field}")
        normalized[field] = text

    narrative = " ".join(normalized[field] for field in _TEXT_FIELDS)
    narrative_years = set(_ordered_int_matches(narrative, _EXACT_YEAR_RE, _EN_YEAR_RE))
    narrative_decades = set(
        _ordered_int_matches(narrative, _ZH_DECADE_RE, _EN_DECADE_RE)
    )
    if not allow_text_time_conflict and any(
        year != parsed_date.year for year in narrative_years
    ):
        raise ValueError("story_origin_text_time_conflict")
    if not allow_text_time_conflict and any(
        decade != (parsed_date.year // 10) * 10 for decade in narrative_decades
    ):
        raise ValueError("story_origin_text_time_conflict")

    constraints = str(explicit_constraints or "").strip()
    if constraints:
        required_date = _explicit_date(constraints)
        age_matches = _ordered_int_matches(constraints, _AGE_RE, _EN_AGE_RE)
        year_matches = _ordered_int_matches(constraints, _EXACT_YEAR_RE, _EN_YEAR_RE)
        if required_date is not None and parsed_date != required_date:
            raise ValueError("story_origin_feedback_mismatch")
        if (
            required_date is None
            and year_matches
            and parsed_date.year != year_matches[-1]
        ):
            raise ValueError("story_origin_feedback_mismatch")
        if age_matches and starting_age != age_matches[-1]:
            raise ValueError("story_origin_feedback_mismatch")

    return normalized


def project_story_origin(
    settings: Mapping[str, Any],
    origin: Mapping[str, Any],
    *,
    allow_text_time_conflict: bool = False,
) -> Dict[str, Any]:
    normalized_origin = validate_story_origin(
        origin, allow_text_time_conflict=allow_text_time_conflict
    )
    projected = deepcopy(dict(settings))
    start_year = _parse_gregorian_date(normalized_origin["start_date"]).year
    starting_age = normalized_origin["starting_age"]

    # These are read-only compatibility projections, not merge targets. Keeping
    # an old era_name/age_range here can silently reintroduce the chronology the
    # canonical origin replaced.
    era = {
        "year": start_year,
        "era_description": normalized_origin["era_description"],
        "world_context": normalized_origin["world_context"],
    }
    age = {
        "age": starting_age,
        "birth_year": start_year - starting_age,
        "age_description": normalized_origin["life_stage_description"],
    }
    projected["story_origin"] = normalized_origin
    projected["start_date"] = normalized_origin["start_date"]
    projected["era"] = era
    projected["age"] = age
    projected.pop("story_origin_needs_review", None)
    return projected


def normalize_legacy_story_origin(
    settings: Mapping[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    current = settings.get("story_origin")
    if isinstance(current, Mapping):
        return validate_story_origin(current), bool(
            settings.get("story_origin_needs_review", False)
        )

    era = settings.get("era") if isinstance(settings.get("era"), Mapping) else {}
    age = settings.get("age") if isinstance(settings.get("age"), Mapping) else {}

    raw_start = settings.get("start_date")
    if raw_start:
        parsed_start = _parse_gregorian_date(raw_start)
    else:
        raw_year = era.get("year", 2024)
        try:
            era_year = int(raw_year)
        except (TypeError, ValueError):
            era_year = 2024
        if not 1 <= era_year <= 9999:
            era_year = 2024
        parsed_start = date(era_year, 1, 1)

    raw_age = age.get("age", 22)
    try:
        starting_age = int(raw_age)
    except (TypeError, ValueError):
        starting_age = 22
    if not 0 <= starting_age <= 120:
        starting_age = 22

    origin = validate_story_origin(
        {
            "revision": 1,
            "start_date": parsed_start.isoformat(),
            "starting_age": starting_age,
            "era_description": str(
                era.get("era_description") or f"公元{parsed_start.year}年"
            ),
            "life_stage_description": str(age.get("age_description") or "人生新阶段"),
            "world_context": str(era.get("world_context") or "故事开始时的社会环境"),
        },
        allow_text_time_conflict=True,
    )
    narrative = " ".join(
        str(era.get(field) or "")
        for field in ("era_name", "era_description", "world_context")
    )
    explicit_years = {int(match) for match in _EXACT_YEAR_RE.findall(narrative)}
    needs_review = any(year != parsed_start.year for year in explicit_years)
    return origin, needs_review


def normalize_preset_story_origin(settings: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a preset with a canonical origin and compatibility projections."""
    origin, needs_review = normalize_legacy_story_origin(settings)
    normalized = project_story_origin(
        settings, origin, allow_text_time_conflict=needs_review
    )
    if needs_review:
        normalized["story_origin_needs_review"] = True
    return normalized


def dated_story_era(settings: Mapping[str, Any]) -> str:
    """Classify an explicit story date, never dates in biographies or prices."""
    origin = settings.get("story_origin")
    era = settings.get("era")
    source = origin if isinstance(origin, Mapping) else era
    if isinstance(source, Mapping):
        label = str(source.get("era_description") or source.get("era_name") or "")
    else:
        label = str(source or "")
    # A time traveller's origin can appear before the destination. Only
    # infer a year from the label when the label describes one time period.
    travel = re.search(r"穿越|时空旅行|time travel", label, re.IGNORECASE)
    if travel:
        target = re.sub(
            r"^(?:回到|来到|回|到|至|to\s+)", "", label[travel.end():].lstrip(), flags=re.I
        ).lstrip()
        if re.match(r"(?:现代|当代|modern|present day)", target, re.I):
            return "modern"
        if re.match(r"(?:古代|[唐宋元明清汉秦周晋隋][代朝]|ancient|medieval)", target, re.I):
            return "ancient"

    start = origin.get("start_date") if isinstance(origin, Mapping) else settings.get("start_date")
    try:
        year = _parse_gregorian_date(start).year
    except ValueError:
        raw = str(era.get("year") or "").strip() if isinstance(era, Mapping) else ""
        if re.fullmatch(r"[0-9]{1,4}", raw):
            year = int(raw)
        else:
            if travel:
                return ""
            match = re.match(r"\s*(?:公元\s*)?([0-9]{3,4})\s*(?:年|$)", label)
            if not match:
                return ""
            year = int(match.group(1))

    # Match the historical and contemporary cutoffs used by scene generation.
    # The transitional period still needs the explicit world description.
    if year >= 1950:
        return "modern"
    if 0 < year < 1800:
        return "ancient"
    return ""


def canonical_story_settings(settings: Mapping[str, Any]) -> Dict[str, Any]:
    """Use story_origin as the sole chronology source when it is present."""
    current = settings.get("story_origin")
    if isinstance(current, Mapping):
        return project_story_origin(settings, current)
    return deepcopy(dict(settings))


_DEPENDENT_CHARACTER_SETTINGS = {
    "world",
    "family",
    "relationships",
    "traits",
    "appearance",
    "character_image",
    "character_images",
    "personality",
    "personality_traits",
    "narrative_style_id",
}


def story_origin_is_locked(state: Mapping[str, Any]) -> bool:
    timeline = state.get("timeline")
    day_index = timeline.get("day_index", 0) if isinstance(timeline, Mapping) else 0
    return bool(
        int(day_index or 0) > 0
        or state.get("day_history")
        or state.get("current_event_data")
        or state.get("round_history")
        or state.get("story_history")
        or state.get("decision_history")
    )


def _profile_identities(state: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    from src.game.continuity_ledger import ContinuityLedger

    fresh = ContinuityLedger()
    fresh.seed_authoritative_identities(state)
    return fresh.immutable_identities


def is_unplayed_profile(state: Mapping[str, Any]) -> bool:
    """Check the original snapshot before refreshing identities or retiring draft art."""
    ledger = state.get("continuity_ledger", {})
    if not isinstance(ledger, dict):
        return False
    # Some weekly imports carry an opaque pre-v2 timeline. A normal settings
    # save must still work, but an uncertain day must never allow reseeding.
    timeline = state.get("timeline")
    if timeline is not None and (
        not isinstance(timeline, Mapping) or timeline.get("day_index", 0) not in (0, "0")
    ):
        return False
    return not (
        story_origin_is_locked(state)
        or state.get("week", 0) not in (0, "0")
        or state.get("current_round", 0) not in (0, "0")
        or state.get("last_round_full_story")
        or ledger.get("timeline") or ledger.get("completed_events")
    )


def refresh_draft_relationships(
    previous: Mapping[str, Any], updated: Dict[str, Any],
) -> bool:
    """Replace only intact, neutral mirrors of a changed pre-play roster."""
    from src.game.relationship_authority import draft_cards, initial_relationships

    original = previous.get("character_settings")
    settings = updated.get("character_settings")
    if not isinstance(original, dict) or not isinstance(settings, dict):
        return False
    if original.get("relationships") == settings.get("relationships"):
        return False
    if not is_unplayed_profile(previous):
        return False
    try:
        old = draft_cards(original)
        new = draft_cards(settings)
    except ValueError:
        # Leave old mirrors alone if their source cannot be reconstructed.
        return False

    scores = dict(previous.get("relationships") or {})
    cast = dict(previous.get("characters") or {})
    neutral, created = initial_relationships(original)
    _, replacement = initial_relationships(settings)
    provenance = previous.get("draft_cast_members")
    if provenance is None:
        # A legacy full card could be a manual collection. Only the original
        # initializer shape, with its matching score, can prove ownership.
        owned = {
            name for name in old
            if (scores.get(name), cast.get(name)) == (neutral[name], created.get(name))
        }
    else:
        owned = set(provenance).intersection(old)
    if not cast:
        # A cold reader fills only an empty table. Preserve that view before
        # inserting the first explicit row, including any saved score.
        for name, card in old.items():
            affinity = scores.setdefault(name, card["affinity"])
            cast[name] = {**card, "affinity": affinity}

    for name in dict.fromkeys((*old, *new)):
        if old.get(name) == new.get(name) and created.get(name) == replacement.get(name):
            continue
        if name in old:
            if name not in owned:
                continue
            # Match the entire card AND score. Creation stores a neutral
            # mirror, loading can expand it, later saves use the full card.
            card = old[name]
            current = scores.get(name), cast.get(name)
            initial = neutral[name], created.get(name)
            loaded = neutral[name], {**card, "affinity": neutral[name]}
            if current not in (initial, loaded, (card["affinity"], card)):
                owned.discard(name)
                continue
            if card.get("interaction_count") or card.get("relationship_history"):
                continue
            if name not in new:
                scores.pop(name, None)
                cast.pop(name, None)
                continue
            if current == initial and name in created and name in replacement and (
                new[name] == {**card, "role": new[name]["role"]}
            ):
                # Preserve the existing creation record for a role-only edit.
                cast[name] = replacement[name]
                continue
        elif name in scores or name in cast:
            continue
        owned.add(name)
        scores[name] = new[name]["affinity"]
        cast[name] = new[name]

    members = [name for name in new if name in owned]
    changed = (
        scores != previous.get("relationships", {}) or cast != previous.get("characters", {})
        or members != provenance
    )
    if changed:
        updated.update(relationships=scores, characters=cast, draft_cast_members=members)
    return changed


def refresh_draft_profile(
    previous: Mapping[str, Any], updated: Dict[str, Any],
) -> bool:
    """Refresh only changed draft identities. Never edit a played ledger."""
    ledger = previous.get("continuity_ledger")
    if not isinstance(ledger, dict) or not is_unplayed_profile(previous):
        return False
    known = ledger.get("immutable_identities")
    if not isinstance(known, dict) or not known:
        return False
    before = _profile_identities(previous)
    after = _profile_identities(updated)
    identities = dict(known)
    for name, identity in known.items():
        old, new = before.get(name), after.get(name)
        if not old or old == new or not isinstance(identity, dict):
            continue
        if identity.get("source") != old["source"]:
            continue
        if not new:
            del identities[name]
            continue
        # Keep aliases, recorded facts and fields unrelated to this edit.
        changed = {key: value for key, value in new.items() if old.get(key) != value}
        identities[name] = {**identity, **changed}

    # Do not materialize a hero on a draft that still relies on lazy seeding.
    hero = updated.get("player_name")
    if previous.get("player_name") in known and hero in after and hero not in known:
        identities[hero] = after[hero]
    if identities == known:
        return False
    updated["continuity_ledger"] = {**ledger, "immutable_identities": identities}
    return True


def _retain_independent_draft_cards(state: Dict[str, Any]) -> None:
    """Keep independent collection choices on the isolated copy of a draft."""
    from src.game.state import CharacterState

    def names(value: object) -> bool:
        return isinstance(value, list) and all(isinstance(n, str) and n.strip() for n in value)

    exclusions = state.get("collection_exclusions", {})
    if not isinstance(exclusions, dict) or not all(names(group) for group in exclusions.values()):
        # The reader's removals survive a reset. An unreadable list cannot
        # authorize either restoring the deleted entries or erasing the list.
        raise ValueError("invalid_collection_exclusions")

    owned = state.pop("draft_cast_members", None)
    cards, scores = state.get("characters"), state.get("relationships")
    state["characters"], state["relationships"] = {}, {}
    if not isinstance(cards, dict) or not isinstance(scores, dict) or not is_unplayed_profile(state):
        return
    if owned is not None and not names(owned):
        return
    generated = set(_profile_identities(state) if owned is None else owned)
    excluded = set(exclusions.get("characters", []))
    for name, card in cards.items():
        if not isinstance(name, str) or not name.strip() or name in generated or name in excluded:
            continue
        score = scores.get(name)
        # A roster edit can leave an old-world card with interactions behind.
        # Keep only unchanged manual defaults, including exact numeric types.
        if not isinstance(card, dict) or type(score) is not int or not 0 <= score <= 100:
            continue
        expected = CharacterState(name=name, affinity=score).model_dump()
        if card != expected:
            continue
        try:
            CharacterState.model_validate(card, strict=True)
        except ValueError:
            # Python equality alone accepts True == 1 and 80.0 == 80,
            # including in nested event thresholds.
            continue
        state["characters"][name] = card
        state["relationships"][name] = score
    if state["characters"]:
        state["draft_cast_members"] = []


def rebase_draft_story_origin(
    state: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    expected_revision: int,
) -> Dict[str, Any]:
    """Atomically derive a clean day-zero state from a complete origin candidate.

    This function is intentionally pure. Persistence callers can validate the
    full candidate, then save the returned state before replacing any live
    session or media cache.
    """
    if story_origin_is_locked(state):
        raise StoryOriginLocked("story_origin_locked")

    settings = state.get("character_settings")
    current_settings = deepcopy(dict(settings)) if isinstance(settings, Mapping) else {}
    current_origin, _ = normalize_legacy_story_origin(current_settings)
    if expected_revision != current_origin["revision"]:
        raise StoryOriginRevisionConflict("story_origin_revision_conflict")

    normalized_candidate = validate_story_origin(candidate)
    normalized_candidate["revision"] = current_origin["revision"] + 1

    for key in _DEPENDENT_CHARACTER_SETTINGS:
        current_settings.pop(key, None)
    projected_settings = project_story_origin(current_settings, normalized_candidate)

    updated = deepcopy(dict(state))
    _retain_independent_draft_cards(updated)
    updated["character_settings"] = projected_settings
    updated["age"] = normalized_candidate["starting_age"]
    updated["timeline_version"] = 2
    updated["timeline"] = build_daily_timeline(
        start_date=normalized_candidate["start_date"], day_index=0
    )
    updated["next_age_day"] = 365

    # Every value below is derived from the old origin and must be regenerated.
    updated["scheduled_events"] = []
    updated["pending_character_introductions"] = []
    updated["narrative_style_id"] = None
    updated["current_event_data"] = None
    updated["resume_view"] = None

    # The ledger normally only merges new roles. An origin change replaces
    # the source profile itself. Refresh only previously materialized names:
    # a new draft may still be waiting for its occupation or player name.
    ledger = updated.get("continuity_ledger")
    if isinstance(ledger, dict) and ledger.get("immutable_identities"):
        ledger["immutable_identities"] = {
            name: identity for name, identity in _profile_identities(updated).items()
            if name in ledger["immutable_identities"]
        }
    return updated
