"""Authoritative handling for preset key people and relationships."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from src.game.opening_profile import opening_profile_text


def normalize_relationships_settings(relationships: Any) -> Dict[str, Any]:
    """Keep the full person records and metadata without sharing the roster list."""
    if isinstance(relationships, list):
        return {"key_people": list(relationships)}
    normalized = dict(relationships) if isinstance(relationships, Mapping) else {}
    people = normalized.get("key_people")
    normalized["key_people"] = list(people) if isinstance(people, list) else []
    return normalized


def companion_context(
    state: Mapping[str, Any], field: str, protagonist_name: str,
) -> dict[str, Any]:
    """A name-keyed score cannot identify a companion while the hero has that name.

    Keep the stored card and explicit family/key-person records intact. Only
    project the two derived tables consumed by story and option requests.
    """
    # Missing optional tables are empty. A corrupt table must still fail
    # the story/option contract before any candidate can be published.
    values = state.get(field, {})
    if not isinstance(values, dict):
        raise TypeError(f"{field} must be a mapping")
    if not protagonist_name or protagonist_name not in values:
        return values
    return {name: value for name, value in values.items() if name != protagonist_name}


def initial_relationships(
    settings: Mapping[str, Any],
) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    """Project the same neutral key-people records on creation and pre-play edits."""
    affinity: dict[str, int] = {}
    characters: dict[str, dict[str, Any]] = {}
    for person in normalize_relationships_settings(settings.get("relationships"))["key_people"]:
        if not isinstance(person, dict):
            continue
        name = person.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        affinity[name] = 50
        if "role" in person or "personality" in person:
            characters[name] = {
                "name": name,
                "role": person.get("role", ""),
                "personality": person.get("personality", ""),
                "background": person.get("background", ""),
                "appearance": person.get("appearance", ""),
                "affinity": 50,
                "mood": 60,
                "trust": 50,
                "active": True,
                "last_interaction_week": 0,
                "interaction_count": 0,
                "status_notes": [],
            }
    return affinity, characters


def draft_cards(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Use the full cold-load projection for people added after creation."""
    from src.game.player_service import PlayerService

    cards = {}
    for person in normalize_relationships_settings(settings.get("relationships"))["key_people"]:
        if not isinstance(person, dict):
            continue
        name = person.get("name")
        if isinstance(name, str) and name.strip():
            cards[name] = PlayerService.character_from_settings(person).model_dump()
    return cards


def extract_required_key_people(character_settings: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Return canonical preset key people from character settings."""
    key_people = normalize_relationships_settings(character_settings.get("relationships"))["key_people"]

    people: List[Dict[str, str]] = []
    seen: set[str] = set()
    for item in key_people:
        if not isinstance(item, Mapping):
            continue

        name = _text(item.get("name"))
        if not name or name in seen:
            continue

        people.append(
            {
                "name": name,
                "role": _text(item.get("role") or item.get("relation")),
                "relationship": _text(item.get("relationship") or item.get("relation")),
                "relationship_desc": _text(
                    item.get("relationship_desc") or item.get("relationship_description")
                ),
                "description": _text(item.get("description")),
            }
        )
        seen.add(name)

    return people


def build_required_cast_constraints(
    character_settings: Mapping[str, Any],
    language: str = "zh",
) -> str:
    """Build prompt constraints that make preset people authoritative."""
    people = extract_required_key_people(character_settings)
    if not people:
        return ""

    if language == "zh":
        lines = [
            "👥 【预设关键人物关系 — canonical name 必须严格使用，不得改名、不得替换】",
        ]
        for person in people:
            lines.append(f"  - {person['name']}：{_person_facts(person)}")
        lines.append(
            "  ⚠️ 以上人物是玩家预设关系网；如需导师、闺蜜、同期等关系，必须使用对应 canonical name。"
        )
        names = "、".join(person["name"] for person in people)
        lines.append(f"  [MUST] 本轮必须至少使用1位预设关键人物：{names}至少一位。")
        lines.append("  [MUST] 不得把这些人物的身份、关系或剧情功能转移给新命名人物。")
        lines.append("  ✅ 非关键背景人物只能使用「路人」「陌生人」「同事」等通用称谓。")
        return "\n".join(lines)

    lines = [
        "[Preset Key People Relationships - canonical names MUST be used; do not rename or replace]",
    ]
    for person in people:
        lines.append(f"  - {person['name']}: {_person_facts(person)}")
    lines.append(
        "  These people are the player's preset relationship network; use the matching canonical name for mentor, friend, peer, or similar roles."
    )
    names = ", ".join(person["name"] for person in people)
    lines.append(f"  [MUST] Each round must use at least one preset key person: one of {names}.")
    lines.append("  [MUST] Do not transfer these identities, relationships, or plot functions to new named people.")
    lines.append("  Generic background people may use labels such as passerby, stranger, or colleague.")
    return "\n".join(lines)


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _person_facts(person: Mapping[str, str]) -> str:
    facts: List[str] = []
    for fact in [
        person.get("role", ""),
        person.get("relationship", ""),
        person.get("relationship_desc", ""),
        person.get("description", ""),
    ]:
        # Older saves can contain a timeline inside an otherwise valid bio.
        # Filter only the prompt view, never the user's stored profile.
        fact = opening_profile_text(fact)
        if fact and fact not in facts:
            facts.append(fact)
    return "；".join(fact for fact in facts if fact) or "关键人物"
