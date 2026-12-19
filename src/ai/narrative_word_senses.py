"""Local, positive evidence for everyday senses of English game vocabulary."""

from __future__ import annotations

import re


def _before(pattern: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + pattern + r")[ \t]+$", re.I)


def _after(pattern: str) -> re.Pattern[str]:
    return re.compile(r"^[ \t]+(?:" + pattern + r")\b", re.I)


# Match only phrases touching this occurrence. Never suppress another use of
# the same word elsewhere in the sentence, including adjacent "save game".
_LEFT = {
    "turn": _before(
        r"at the|sharp|wide|gentle|left|right|in|quarter|half"
        r"|I|we|you|they|can|could|will|would|must|might|should|[a-z]+n['’]t"
        r"|(?:have|has|had|begin|began|started|tried|refused|managed)\s+to"
        r"|(?:let|watch(?:ed)?|see|saw|feel|felt)\s+(?:it|them|him|her)"
    ),
    "level": _before(
        r"sea|eye|water|fuel|oil|ground|noise|shoulder|waist|street|upper|lower"
        r"|(?:voice|gaze|chin|head|tray|lamp)(?:\s+(?:was|stayed|remained))?"
    ),
    "system": _before(
        r"emergency|backup|alarm|warning|electrical|navigation|solar|heating"
        r"|ventilation|drainage|irrigation|nervous|immune|public transit"
    ),
    "load": _before(r"heavy|light|full|cargo|truck|laundry"),
    "player": _before(r"record|cassette|piano|violin|guitar|flute|chess|football|baseball"),
    "game": _before(r"chess|card|board|football|baseball|basketball|tennis"),
    "simulation": _before(r"storm|weather|flight|climate|computer"),
    "stats": _before(r"batting|pitching|season|match"),
}
_RIGHT = {
    "turn": _after(
        r"(?:hard\s+)?(?:to\s+(?:the\s+)?)?(?:port|starboard|left|right|north|south|east|west)"
        r"|back|around|away|(?:it|them)\s+over|to\s+(?:face|look|see)"
        r"|(?:the|a|his|her|their)\s+(?:key|handle|knob|wheel|page|corner|head|shoulders)"
        r"|(?:off|on)\s+the\s+(?:light|lamp|radio|tap|motor)"
        r"|(?:in|of)\s+the\s+(?:lock|road|staircase|path|trail)|at\s+the\s+wheel"
        r"|of\s+(?:the\s+)?(?:century|year|tide|events)|for\s+the\s+(?:worse|better)"
    ),
    "level": _after(r"with"),
    "save": _after(
        r"for|lives|(?:a|his|her|their)\s+life|(?:their|our)\s+lives"
        r"|(?:the\s+)?(?:remaining\s+|enough\s+)?(?:fuel|water|oil|time|money)"
        r"|(?:the|a)\s+(?:child|boy|girl|baby|crew|ship|village)"
        r"|(?:him|her|them)(?:\s+from|(?!\s+\w))"
    ),
    "load": _after(
        r"of\s+(?:bricks|wood|coal|laundry|grain|cargo|hay)"
        r"|(?:the\s+)?(?:cart|wagon|truck|boat|ship|cargo|crates|boxes)"
    ),
    "game": _after(r"of\s+(?:chess|cards|football|baseball|tennis|checkers)"),
    "restart": _after(r"(?:the\s+)?(?:engine|motor|generator|pump|boiler|machine)"),
    "quest": _after(r"for\s+(?:a\s+cure|the\s+truth|justice|knowledge|peace)"),
}
_UI_COMMAND = re.compile(
    r"""\b(?:press|tap|click|select|choose)\s+(?:on\s+)?(?:(?:the|an?)\s+)?(?:["'“‘](?:the\s+)?)?$""",
    re.I,
)
_LABEL = re.compile(
    r"""^(?:-based\b|["'”’]?\s+(?:#?\d|(?:button|menu|counter|limit|number|order|timer)\b))""",
    re.I,
)
_TURN_END = _after(r"(?:has |had )?ended|(?:is|was) over|begins?|expires?")
_TURN_NUMBER = _after(r"one|two|three|four|five|six|seven|eight|nine|ten")
_NO_OPTION = _before(r"no(?: other)?")
_ONLY_OPTION = _before(r"only")
_ORDINAL = _before(r"the\s+(?:first|second|third|[a-z]{2,16}th|\d+(?:st|nd|rd|th))")
_ROUTE = re.compile(r"\b(?:stairs?|staircase|stairway|stairwell|treads?|steps?|road|path|trail)\b", re.I)
_GAME_ACTION = re.compile(
    r"\b(?:moves?\s+(?:left|remaining)|remaining\s+moves?|extra\s+move|timer\s+(?:ran out|expired)"
    r"|(?:spends?|spent|uses?|used|claims?|claimed|collects?|collected)\s+"
    r"(?:(?:the|a|your|her|his|their)\s+)?bonus(?:es)?"
    r"|(?:rolls?|rolled|throw|threw)\s+(?:(?:the|a)\s+)?(?:die|dice)"
    r"|(?:action|victory|skill)\s+points?)\b",
    re.I,
)


def is_ordinary_english_use(text: str, occurrence: re.Match[str]) -> bool:
    """Check one word in a bounded window, giving explicit UI commands priority."""
    word = occurrence.group(1).lower()
    start, end = occurrence.span(1)
    before, after = text[max(0, start - 96):start], text[end:end + 96]
    if _UI_COMMAND.search(before) or _LABEL.match(after):
        return False

    if word == "turn" and (
        _TURN_END.match(after) or (re.search(r"\bin $", before, re.I) and _TURN_NUMBER.match(after))
    ):
        return False
    if word == "turn" and (ordinal := _ORDINAL.search(before)):
        # The route might be in adjacent dialogue, but a game action in
        # the same sentence wins even if the previous sentence named stairs.
        left = re.split(r"[.!?\n]", before)[-1]
        right = re.split(r"[.!?\n]", after, maxsplit=1)[0]
        return bool(
            (_ROUTE.search(before) or _ROUTE.search(after))
            and not _GAME_ACTION.search(left)
            and not _GAME_ACTION.search(right)
            and not _UI_COMMAND.search(before[:ordinal.start()])
        )
    if word == "option":
        prefix = None
        if re.match(r" (?:but|except) to\b", after, re.I):
            prefix = _NO_OPTION.search(before)
        elif re.match(r" (?:was|is) to\b", after, re.I):
            prefix = _ONLY_OPTION.search(before)
        return bool(prefix and not _UI_COMMAND.search(before[:prefix.start()]))
    if word in _LEFT and (phrase := _LEFT[word].search(before)):
        return not _UI_COMMAND.search(before[:phrase.start()])
    return word in _RIGHT and bool(_RIGHT[word].match(after))
