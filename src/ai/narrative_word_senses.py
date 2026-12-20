"""Local, positive evidence for everyday senses of English game vocabulary."""

from __future__ import annotations

import re
from typing import Optional


def _before(pattern: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + pattern + r")[ \t]+\Z", re.I)


def _after(pattern: str) -> re.Pattern[str]:
    return re.compile(r"^[ \t]+(?:" + pattern + r")\b", re.I)


# Match only phrases touching this occurrence. Never suppress another use of
# the same word elsewhere in the sentence, including adjacent "save game".
_ROTATING_NOUN = (
    r"(?:key|lock|knob|handle|latch|dial|valve|wheel|cylinder|gear|crank|lens|dome|"
    r"page|screw|bolt|lever|pulley|shaft|rotor|head|shoulder)"
)
_ROTATING_PART = rf"{_ROTATING_NOUN}s?"
_ROTATION = r"(?:counter-?|anti-?)?clockwise"
_DIRECTION = r"(?:hard\s+)?(?:to\s+(?:the\s+)?)?(?:port|starboard|left|right|north|south|east|west)"
_FRACTION = re.compile(r"\b(?:half|quarter)[-‐‑]$", re.I)

_LOAD_COMPOUND = re.compile(
    r"^[-‐‑](?:bearing|carrying)\b|^[ \t]+bearing[ \t]+"
    r"(?:walls?|columns?|beams?|capacity|structures?|supports?)\b",
    re.I,
)

# Require a verb phrase, not just an adverb next to a possible turn label.
# Keep it on the same line and retain the start of the phrase for UI checks.
_MODAL = r"(?:can|could|will|would|shall|should|may|might|must|cannot|(?:ca|could|wo|would|should|must)n['’]t)"
_MODIFIER = (
    r"(?:ever|never|not|still|even|again|now|finally|eventually|only|also|first|actually|"
    r"really|barely|hardly|quite|just|possibly|probably|occasionally|freely|slowly|easily|safely"
    r"|no[ \t]+longer|once[ \t]+again)"
)
_STRUCTURE = (
    r"(?:the|a|an|this|that|our|their|his|her)[ \t]+"
    r"(?:(?:old|abandoned|damaged|ruined|wooden|stone|brick)[ \t]+){0,2}"
    r"(?:building|dome|observatory|lighthouse|house|roof|tower|warehouse|mill|barn|church|library|bridge)"
)
_RESCUER = r"(?:I|she|he|we|they|you|anyone|(?:one|a)[ \t]+person(?:[ \t]+with[ \t]+(?:a|an|the)[ \t]+[a-z-]+)?)"
_RESCUE_PURPOSE = _before(
    rf"{_STRUCTURE}[ \t]+(?:(?:that|which)[ \t]+)?{_RESCUER}[ \t]+"
    r"(?:(?:had|have|has)[ \t]+)?(?:come|came|returned)(?:[ \t]+(?:here|back))?[ \t]+to"
)
# In "how much of the dome ... could actually save", the object precedes
# the verb. Do not extend the exception to "save to slot 1" or "save and quit".
_FRONTED_STRUCTURE = _before(
    rf"how[ \t]+much[ \t]+of[ \t]+{_STRUCTURE}[ \t]+"
    rf"(?:{_RESCUER}[ \t]+{_MODAL}|{_MODAL}[ \t]+{_RESCUER})"
    rf"(?:[ \t]+{_MODIFIER}){{0,2}}(?:[ \t]+be[ \t]+able[ \t]+to)?"
)
_OBJECT_BOUNDARY = r"""(?=[ \t]*(?:$|[.,;:!?”’"'])|\n)"""

# Motion must govern this particular bend. Stairs elsewhere in the story
# do not change the meaning of "spend the rest of the turn".
_ROUNDING_BEND = _before(
    r"(?:(?:climb|ascend|descend|round)(?:s|ed|ing)?|walk(?:s|ed|ing)?[ \t]+(?:up|down|around))"
    r"[ \t]+(?:the[ \t]+rest[ \t]+of[ \t]+)?(?:a|the)(?:[ \t]+(?:last|next|final))?"
)
# "It left" can also start a new clause after a noun, with any number
# of modifiers ("on her very last turn it left the board"). Require a
# verb or an instruction for that reading of "left" as a direction.
_DIRECTED_OBJECT = _after(rf"(?P<ambiguous>it[ \t]+left)|(?:it|them)[ \t]+(?:a[ \t]+little[ \t]+)?{_DIRECTION}")
_SEQUENCE_BEND = _before(r"the[ \t]+(?:next|last|final)")
_LEAVING_ROUTE = _after(
    r"it[ \t]+left[ \t]+(?:the|its|a)[ \t]+(?:road|path|trail|bridge|highway|lane|tracks?|rails?)"
)
_LEAVING_PLAY_AREA = _after(r"it[ \t]+left[ \t]+(?:the|its|a)[ \t]+(?:board|deck|table)")
_STEP_WORD = r"(?:first|next|then|finally|now|please)"
_INSTRUCTION_START = re.compile(
    rf"""(?:^|[.!?,;:…—\n])[ \t]*(?:["'“‘][ \t]*)?(?:{_STEP_WORD}[ \t]+)?\Z""", re.I
)
_POSSESSIVE = r"(?:my|your|his|her|our|their)"
# One owner's turn and several guards' turn are both noun phrases.
_NAMED_OWNER = r"[a-z-]+(?:['’]s|s['’])"
_CARDINAL = r"(?:one|two|three|four|five|six|seven|eight|nine|ten)"
# "Both" and "north" also end in th. Neither numbers a turn.
_ORDINAL_NUMBER = (
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth"
    r"|[a-z]{2,6}(?:teenth|tieth)|hundredth|thousandth|millionth|\d+(?:st|nd|rd|th))"
)
_ROUTE_COMPLEMENT = _after(
    r"(?:in|of)\s+the\s+(?:(?P<road>road|path|trail)|stairs?|staircase|stairwell|stairway)"
)
_PAIRED_MODIFIER = r"(?:one|first|next)[ \t]+and[ \t]+(?:only|last|final)"
_TURN_MODIFIER = (
    rf"(?:last|next|final|whole|entire|other|{_ORDINAL_NUMBER}|one|more|only|own|very|remaining"
    rf"|current|extra|free|bonus|available|unused|full|sole|additional|{_PAIRED_MODIFIER})"
)
# A cost or control can govern a complete noun phrase, including modifiers
# we have never seen ("the newly awarded extra turn"). Stop at a new
# determiner, preposition or clause: "spent an hour at the next turn".
_TURN_DETERMINER = rf"(?:an?|the|each|every|another|any|either|this|that|{_POSSESSIVE})"
_NOUN_BOUNDARY = (
    rf"(?:{_TURN_DETERMINER}|at|in|on|by|for|from|of|to|into|near|past|around|through|with"
    r"|before|after|as|while|when|until|and|or|but|then)"
)
_PHRASE_BOUNDARY = (
    rf"(?:{_NOUN_BOUNDARY}"
    # "Spent the afternoon observing cars turn" has an activity
    # with its own subject. "The last remaining bonus turn" does not.
    rf"|(?!{_TURN_MODIFIER}\b)[a-z-]+ing"
    rf"(?=(?:[ \t]+{_TURN_MODIFIER}){{0,2}}[ \t]+(?!{_TURN_MODIFIER}\b)[a-z]))"
)
# Cross "of" only for a quantity. "Used a map of the turn" has a
# different object from "used the last part of the turn".
_PART_OF_TURN = (
    r"(?:(?:the|a|one|three)[ \t]+)?(?:(?:first|last|entire|remaining)[ \t]+)?"
    r"(?:rest|whole|remainder|most|all|some|much|part|portion|half|quarters?|thirds?)[ \t]+of"
)
_TURN_REFERENCE = (
    r"(?:(?:almost|nearly|virtually|about|roughly|only|just)[ \t]+)?"
    rf"(?:(?P<portion>{_PART_OF_TURN})[ \t]+)?"
    rf"(?:{_TURN_DETERMINER}|one|its|{_NAMED_OWNER})"
    rf"(?:[ \t]+(?:{_PAIRED_MODIFIER}|(?!{_PHRASE_BOUNDARY}\b)[a-z0-9-]+(?:['’]s|s['’])?)){{0,4}}"
    rf"|{_TURN_MODIFIER}(?:[ \t]+{_TURN_MODIFIER}){{0,3}}"
)
# Cost and timing cues qualify an otherwise ambiguous route, never an
# independent meaning such as "waited for the turn of the tide".
_SPENT_TURN = _before(
    r"(?:spend(?:s|ing)?|spent|(?P<use>use[sd]?|using)|los(?:es?|t|ing)|skip(?:s|ped|ping)?"
    r"|(?P<wait>wait(?:s|ed|ing)?[ \t]+for)|(?P<passing>pass(?:ed|es|ing)?))"
    rf"[ \t]+(?:{_TURN_REFERENCE})"
)
# Ownership alone is less specific. Do not read "her mother turn"
# as a modified game turn just because it starts with a possessive.
_POSSESSIVE_TURN = _before(rf"{_POSSESSIVE}(?:[ \t]+{_TURN_MODIFIER}){{0,4}}")
# A possessive can refer to a planned bend ("missed our turn in
# the road"). "Take your turn" is ambiguous in a room or stairwell.
_APPROACH_BEND = _before(
    r"miss(?:es|ed|ing)?|oversh(?:oot(?:s|ing)?|ot)|(?:approach|reach)(?:es|ed|ing)?"
    r"|round(?:s|ed|ing)?|look(?:s|ed|ing)?[ \t]+for|mak(?:es?|ing)|made"
)
_ROAD_MANEUVER = _before(r"tak(?:es?|ing|en)|took")
_BEND_REFERENCE = _before(_TURN_REFERENCE)
_GAME_TURN_QUALIFIER = re.compile(r"\b(?:bonus|free|unused|remaining|available|extra)\b", re.I)
# "Use the turn" can refer to the physical shape of the route. Require
# a spatial role or maneuver, not just "to ..." (e.g. "to cast a spell").
_BEND_ROLE = (
    r"(?:cover|shelter|protection|concealment|screen|shield|windbreak|landmark|marker"
    r"|(?:hiding|meeting|vantage|reference|rallying)[ \t]+(?:place|spot|point))"
)
_BEND_PURPOSE = _after(
    r"(?:(?:as|for)|to[ \t]+(?:take|seek|find|provide|get))[ \t]+"
    rf"(?:(?:a|an|the|some)[ \t]+)?{_BEND_ROLE}"
    r"|to[ \t]+(?:hide|escape|evade|slow[ \t]+down|change[ \t]+direction"
    r"|(?:get|stay|slip|move)[ \t]+out[ \t]+of[ \t]+sight)"
)
# A visibility predicate belongs to the bend, unlike the goal of a person
# waiting for a turn ("to hide", "to play a card").
_BEND_VISIBILITY = _after(
    r"to[ \t]+(?:(?:finally|slowly|gradually|eventually|again)[ \t]+){0,2}"
    r"(?:come[ \t]+(?:back[ \t]+)?into[ \t]+(?:clear[ \t]+)?(?:view|sight|focus)"
    r"|(?:re)?appear|emerge|(?:become|grow|be)[ \t]+(?:clearly[ \t]+)?visible"
    r"|be[ \t]+revealed|(?:reveal|show)[ \t]+itself)"
)
_PASS_VEHICLE = _after(
    r"to[ \t]+(?:overtake|pass)[ \t]+(?:a|an|the)[ \t]+"
    r"(?:car|truck|bus|lorry|van|vehicle|cart|coach|motorcycle|cyclist)"
)

# A tool has a name or a role as an instrument. "Borrowed" alone is
# ambiguous ("they played a borrowed level"). Keep the whole phrase for
# commands such as "Press Use a spirit level".
_TOOL_OWNER = rf"(?:a|the|{_POSSESSIVE})"
_HOLD_TOOL = r"(?:hold(?:s|ing)?|held|pick(?:s|ed|ing)?[ \t]+up)"
_CARRY_TOOL = r"(?:with|us(?:e[sd]?|ing)|pack(?:s|ed|ing)?|carr(?:y|ies|ied|ying)|put(?:ting)?[ \t]+down)"
_TOOL_ACTION = (
    rf"(?:{_HOLD_TOOL}|{_CARRY_TOOL}|lift(?:s|ed|ing)?|reach(?:es|ed|ing)?[ \t]+for)"
)
_INSTRUMENT_KIND = r"(?:spirit|bubble|laser|(?:carpenter|builder|surveyor)['’]s)"
_LEVEL_TOOL = _before(
    r"(?:measur(?:e[sd]?|ing)|(?:check|inspect)(?:s|ed|ing)?)(?:[ \t]+[a-z-]+){1,4}"
    rf"[ \t]+(?:with|using)[ \t]+{_TOOL_OWNER}(?:[ \t]+borrowed)?"
    rf"|{_TOOL_ACTION}[ \t]+{_TOOL_OWNER}[ \t]+borrowed"
    rf"|(?:{_TOOL_ACTION}[ \t]+)?(?:{_TOOL_OWNER}[ \t]+)?"
    rf"(?:borrowed[ \t]+)?{_INSTRUMENT_KIND}"
)
# A later mention of the instrument often drops its full name. Require
# handling the tool or listing it alongside another piece of equipment.
_LEVEL_MATERIAL = r"(?:brass|steel|wooden|metal|aluminium|aluminum)"
_HELD_LEVEL = _before(
    rf"(?:(?:the[ \t]+)?person[ \t]+)?{_HOLD_TOOL}"
    rf"[ \t]+{_TOOL_OWNER}(?:[ \t]+{_LEVEL_MATERIAL})?"
)
_CARRIED_LEVEL = _before(
    rf"{_CARRY_TOOL}[ \t]+{_TOOL_OWNER}(?:[ \t]+{_LEVEL_MATERIAL})?"
    rf"|(?:saw|see|seen|found|find)[ \t]+{_TOOL_OWNER}[ \t]+borrowed"
)
_LEVEL_BUBBLE = _before(rf"(?:the[ \t]+)?bubble[ \t]+(?:in|inside|on)[ \t]+{_TOOL_OWNER}")
# Keep the carrying verb and equipment together, including when the
# instrument comes last in the list instead of first.
_CARRIED_WITH_TOOLS = _before(
    rf"carr(?:y|ies|ied|ying)[ \t]+(?:{_TOOL_OWNER}[ \t]+"
    r"(?:notebook|ruler|pencil|tape(?:[ \t]+measure)?|hammer|chisel)"
    rf"(?:,?[ \t]+and[ \t]+|,[ \t]+)){{1,3}}{_TOOL_OWNER}"
)
_OTHER_TOOLS = (
    r"and[ \t]+(?:a|the|two|some)[ \t]+"
    r"(?:notebooks?|rulers?|pencils?|tape[ \t]+measures?|measuring[ \t]+tape|hammers?|chisels?)"
)
_TOOL_LIST = _after(_OTHER_TOOLS)
_MATERIAL_LEVEL = _before(rf"{_TOOL_OWNER}[ \t]+{_LEVEL_MATERIAL}")
_SUPPLIES = re.compile(
    r"^,?[ \t]+(?:and[ \t]+)?(?:a|the)[ \t]+(?:tin|box|roll|coil|bag|jar)[ \t]+of\b", re.I
)
_TOOL_SURFACE = _before(
    rf"(?:(?:the[ \t]+)?(?:cold[ \t]+)?{_LEVEL_MATERIAL})[ \t]+of[ \t]+{_TOOL_OWNER}"
)
_LEVEL_DESCRIPTION = _before(rf"{_TOOL_OWNER}(?:[ \t]+(?:old|{_LEVEL_MATERIAL}))?")
_BUBBLE_DESCRIPTION = re.compile(
    rf"^(?:,[ \t]+its|[ \t]+(?:has|had)[ \t]+a"
    rf"|[ \t]+(?:is|was)[ \t]+a[ \t]+{_LEVEL_MATERIAL}[ \t]+[a-z-]+[ \t]+with[ \t]+a)"
    r"[ \t]+bubble[ \t]+(?:in|resting|floating|sitting|drifting|sliding)\b", re.I,
)
# The bubble can be the subject of the next clause ("The level's
# bubble drifted") or a separate observation immediately after a look.
_BUBBLE_VERB = r"drift(?:s|ed)?|mov(?:es?|ed)|settle[sd]?|held|wobble[sd]?|slid|trembl(?:e[sd]?|ing)"
_BUBBLE_MOTION = rf"bubble[ \t]+(?:{_BUBBLE_VERB})"
_BUBBLE_OF = _before(rf"bubble[ \t]+of[ \t]+{_TOOL_OWNER}")
_BUBBLE_IN_MOTION = _before(
    rf"(?:still[ \t]+)?(?:shivering|trembling|drifting|floating|moving|wobbling)[ \t]+"
    rf"bubble[ \t]+of[ \t]+{_TOOL_OWNER}"
)
_BUBBLE_MOVED = _after(_BUBBLE_VERB)
_SLIDE_DISTANCE = _after(r"a[ \t]+hand['’]s[ \t]+width[ \t]+(?:left|right)")
_TOOL_BUBBLE = re.compile(rf"^['’]s[ \t]+{_BUBBLE_MOTION}\b", re.I)
_INSPECT_TOOL = _before(
    rf"(?:(?:look(?:s|ed|ing)?|glanc(?:e[sd]?|ing))[ \t]+at|check(?:s|ed|ing)?)[ \t]+{_TOOL_OWNER}"
)
_NEXT_BUBBLE = re.compile(
    rf"^(?:[ \t]+(?:again|one[ \t]+more[ \t]+time))?[.][ \t]+(?:The|Its)[ \t]+{_BUBBLE_MOTION}\b", re.I,
)
_LEFT_TOOL = _before(rf"(?:left|kept|leaves?|keeps?)[ \t]+{_TOOL_OWNER}")
_STORAGE_LOCATION = _after(r"in[ \t]+(?:the|a|his|her)[ \t]+(?:shed|workshop|tool[ -]?(?:box|bag|chest))")
_OWNERSHIP_REPLY = re.compile(r"""^[.?!]["'”’]?\s+["'“‘]?the[ \t]+$""", re.I)
_TOOL_ORIGIN = _after(
    rf"(?:was|is)[ \t]+{_POSSESSIVE}[ \t]+(?:father|mother|grandfather|grandmother)['’]s{_OBJECT_BOUNDARY}"
)
_DELIVER_TOOL = _before(rf"(?:bring|bringing|brought)[ \t]+{_TOOL_OWNER}")
_BORROWER = _before(r"(?:had|has|have)[ \t]+a")
_DUE_BACK = _after(
    r"(?:she|he|they|we|I)[ \t]+(?:had|has|have)[ \t]+to[ \t]+return[ \t]+(?:by|before)"
)
_BRING_TOOL = _before(rf"(?:brought|brings?)[ \t]+{_TOOL_OWNER}")
_TOOL_PURPOSE = _after(r"to[ \t]+prove[ \t]+it|because")
_LEVEL_LABEL = _before(r"(?:new|previous|next|current|last|bonus|starting|difficulty)")
# A progression verb must govern the instrument phrase directly. In
# "reached for her spirit level", the preposition prevents that reading.
_LEVEL_BOUNDARY = (
    rf"(?:{_TOOL_ACTION}|for|to|by|from|across|along|over|under|behind|past|above|below|into"
    r"|through|at|on|in|inside|outside|around|near|beyond|beside|towards?|beneath|onto"
    r"|between|underneath|alongside|as|while|and|or|but|then)"
)
_LEVEL_PROGRESS = _before(
    r"(?:(?:earn|gain|unlock)(?:ed|s|ing)?|reach(?:ed|es|ing)?|complet(?:e[sd]?|ing))"
    rf"(?:[ \t]+(?!{_LEVEL_BOUNDARY}\b)[a-z-]+(?:['’]s)?){{0,4}}"
)
# "Set the level" can also mean selecting difficulty. A work surface
# identifies placement, while a definite reference without one needs a
# recent identifiable tool and a handling or measurement predicate.
_PLACE_TOOL = _before(
    rf"(?:set(?:s|ting)?|plac(?:e[ds]?|ing)|rest(?:s|ed|ing)?|put(?:s|ting)?|lay(?:s|ing)?|laid)"
    rf"[ \t]+{_TOOL_OWNER}(?:[ \t]+{_LEVEL_MATERIAL})?"
)
_SURFACE_NOUN = r"(?:rail(?:ing)?|sill|windowsill|beam|table|(?:work)?bench|ledge|frame|doorframe|floor|board|wall|shelf|tripod|desk|plate)"
_WORK_SURFACE = _after(
    r"(?:down[ \t]+)?(?:on(?:to)?|along|across|against|over|under|beside|atop)"
    rf"[ \t]+(?:the|a|an|its|his|her)[ \t]+(?:(?:iron|steel|wooden|stone|brass|old)[ \t]+)?{_SURFACE_NOUN}"
)
_WORKPIECE = re.compile(rf"\b{_SURFACE_NOUN}\b", re.I)
_AGAINST_IT = _after(r"(?:against|along|across|on)[ \t]+it")
_FETCH_TOOL = _before(rf"fetch(?:es|ed|ing)?[ \t]+{_TOOL_OWNER}")
_FETCHED_PLACEMENT = re.compile(
    r"^(?:[ \t]+again)?[ \t]+and[ \t]+(?:laid|set|put|placed)[ \t]+it\b", re.I,
)
_BUILDING_STOREY = _before(
    r"(?:see|inspect(?:s|ed|ing)?|above|below|beneath|down[ \t]+to)[ \t]+the[ \t]+(?:foundation|basement|cellar)"
)
_LEVEL_ACTION = _after(
    r"(?:the|a|his|her|their)[ \t]+(?:(?:tripod|camera)[ \t]+)?"
    r"(?:camera|tripod|head|platform|table|beam|floor|frame|shelf|ground|plate)"
)
# A bare or material-qualified instrument needs a concrete predicate.
# Check the clause of this occurrence, not a reference in a later sentence.
_CARRY_BY_HAND = _before(
    rf"(?:{_CARRY_TOOL}|took|takes?|taking|has|have|had)[ \t]+{_TOOL_OWNER}(?:[ \t]+{_LEVEL_MATERIAL})?"
)
_IN_HAND = _after(rf"in[ \t]+{_POSSESSIVE}[ \t]+hands?")
_SECOND_LOOK = _before(rf"then[ \t]+at[ \t]+{_TOOL_OWNER}")
_UNDER_ARM = _after(rf"under[ \t]+{_POSSESSIVE}[ \t]+arm")
_TUCKED_TOOL = _before(rf"tuck(?:s|ed|ing)?[ \t]+{_TOOL_OWNER}")
_RAISED_TOOL = _before(rf"(?:hold(?:s|ing)?|held)[ \t]+up[ \t]+{_TOOL_OWNER}")
_READING_AFTER_PLACEMENT = _after(
    r"down[ \t]+and[ \t]+(?:[a-z]+[ \t]+){1,6}(?:reading|measurement|bubble)"
)
_RESTING_TOOL = _after(r"lay|lies|sat|sits|rest(?:ed|s)")
_MOVING_BUBBLE = re.compile(
    r"\b(?:the|its|a)[ \t]+(?:[a-z-]+[ \t]+){0,2}bubble[ \t]+(?:still[ \t]+)?"
    r"(?:a[ \t]+hair|resting|floating|drifting|moving|settle[ds]?|trembl(?:e[sd]?|ing))\b", re.I,
)
_POSITION_TOOL = _before(
    rf"(?:(?:took|takes?|taking)[ \t]+out|slid(?:e[sd]?|ing)?)"
    rf"[ \t]+{_TOOL_OWNER}(?:[ \t]+{_LEVEL_MATERIAL})?"
)
_LAID_DOWN = _after(r"(?:and[ \t]+)?(?:laid|lay|placed|set)[ \t]+it[ \t]+(?:on|across|against|over)")
_SLIDE_DIRECTION = re.compile(r"^[ \t]+(?:sideways|slowly|carefully)\b", re.I)
_TOOL_ROTATION = _after(r"(?:a|one)[ \t]+(?:quarter|half|full)[ -]turn")
_IS_TOOL = r"(?:was|is)[ \t]+an?[ \t]+(?:old[ \t]+)?"
_TOOL_DEFINITION = _after(rf"{_IS_TOOL}{_INSTRUMENT_KIND}[ \t]+level")
_RETURN_TO_TOOL = _before(rf"turn(?:s|ed|ing)?[ \t]+back[ \t]+to[ \t]+{_TOOL_OWNER}")
_SETTLED_TOOL = _after(r"settl(?:e[ds]?|ing)")
_INSTRUMENT = re.compile(
    rf"\b(?:(?:{_TOOL_OWNER}[ \t]+level[ \t]+{_IS_TOOL})?(?:{_INSTRUMENT_KIND}|{_LEVEL_MATERIAL})"
    rf"[ \t]+level|{_HOLD_TOOL}[ \t]+{_TOOL_OWNER}[ \t]+level"
    rf"|{_TOOL_OWNER}[ \t]+(?:borrowed[ \t]+)?level(?=[ \t]+{_OTHER_TOOLS}\b)"
    r"|tool[ -]?(?:roll|box|belt|kit))\b", re.I,
)
_INSTRUMENT_BUBBLE = re.compile(rf"\blevel(?=['’]s[ \t]+{_BUBBLE_MOTION}\b)", re.I)
_HANDLE_INSTRUMENT = _before(
    rf"(?:(?:lower|lift|check)(?:s|ed|ing)?|rais(?:e[ds]?|ing)|mov(?:e[sd]?|ing)|reads?|carried|took|takes?|taking"
    rf"|(?:start(?:s|ed|ing)?|begin(?:s|ning)?|began)[ \t]+with)[ \t]+(?:the|{_POSSESSIVE})"
)
# A subsequent predicate can identify the object as a playable stage
# even when its name has been replaced by a pronoun.
_PLAY_LEVEL = re.compile(
    r"\b(?:(?:re)?play(?:s|ed|ing)?(?:[ \t]+through)?[ \t]+it\b(?![ \t]+(?:safe|by[ \t]+ear)\b)"
    r"|beat(?:s|en|ing)?[ \t]+it\b(?![ \t]+with[ \t]+(?:an?|the)[ \t]+(?:hammer|mallet|stick)\b))", re.I,
)
_CARRYING_TOOL = _before(rf"carr(?:y|ies|ying)[ \t]+(?:the|{_POSSESSIVE})")
_HANDLED = re.compile(
    rf"^{_OBJECT_BOUNDARY}|^[ \t]+(?:and|before|after|while|as|until|towards?|back|gently|carefully)\b", re.I,
)
_READING = _after(
    rf"(?:says?|said)[ \t]+otherwise{_OBJECT_BOUNDARY}|(?:tells?|told)[ \t]+(?:me|us|him|her|them|you){_OBJECT_BOUNDARY}"
    r"|(?:show(?:s|ed|ing)?|indicat(?:es?|ed|ing)|reads?)[ \t]+(?:a[ \t]+(?:slight[ \t]+)?(?:tilt|slope)|zero)"
)
# Recognize the physical subject together with its predicate, so that
# an unquoted label cannot hide a command behind "is supposed to".
_MECHANISM = (
    r"(?:(?:the|an?|its|this|these|those|their)[ \t]+)?"
    r"(?:(?:brass|old|rusty|iron|metal|wooden|steel)[ \t]+)?"
    rf"(?:{_ROTATING_PART}|rings?|motors?|engines?)"
)
_DESIGNED_TO_TURN = _before(
    rf"(?:{_MECHANISM}|it|they)[ \t]+(?:is|are|was|were)[ \t]+(?:(?:not|never)[ \t]+)?"
    r"(?:supposed|meant|designed|built|intended)[ \t]+to"
)
_RESTORE_MOTION = _before(rf"(?:{_MECHANISM}|it|they)[ \t]+{_MODAL}[ \t]+be[ \t]+made[ \t]+to")
_ROTATING_MACHINE = re.compile(rf"\b{_MECHANISM}\b", re.I)
_STRUCTURAL_LOAD = _before(r"(?:chang(?:es?|ed|ing)|increas(?:es?|ed|ing)|reduc(?:es?|ed|ing))[ \t]+the")
_LOADED_PART = _after(r"on[ \t]+the[ \t]+(?:ring|frame|track|mount|shaft|bearing)")
_BY_HAND = _after(
    r"(?:(?:it|them)[ \t]+)?(?:back[ \t]+)?(?:by[ \t]+hand|manually|with[ \t]+both[ \t]+hands)"
)
_MANUAL_SUBJECT = _before(rf"{_MECHANISM}|{_MODAL}[ \t]+{_RESCUER}")
_GIVE_ROTATION = r"(?:give[sn]?|gave|giving)"
_GIVE_RECIPIENT = rf"{_GIVE_ROTATION}[ \t]+(?:him|her|us|them|you|me)"
_TURN_ALLOCATION = _before(rf"{_GIVE_RECIPIENT}[ \t]+(?:one|a|1)")
_RECIPIENT = _before(_GIVE_RECIPIENT)
_TWIST = _before(
    rf"(?:with|{_GIVE_ROTATION}[ \t]+{_MECHANISM})[ \t]+"
    r"(?:a|one)(?:[ \t]+single)?[ \t]+(?:stiff|firm|slow|hard|quick|careful|deliberate|slight)"
    rf"|{_GIVE_ROTATION}[ \t]+{_MECHANISM}[ \t]+(?:a|one|1)(?:[ \t]+(?:more|full|complete|single))?"
    # "Give it one turn" needs an antecedent. Neither "it" on its own
    # nor a group of recipients identifies a physical mechanism.
    rf"|{_MECHANISM}[.,!:][ \t]+(?:then[ \t]+)?{_GIVE_ROTATION}[ \t]+it[ \t]+(?:a|one|1)"
    r"(?:[ \t]+(?:single|slow|full|complete))?"
)
_ROTATING_OBJECT = _after(rf"of[ \t]+{_MECHANISM}")
_AT_WHEEL = _after(r"at[ \t]+the[ \t]+wheel")

# Include the governing verb in a possible button label. Without it,
# "turn again" and "a good turn" can both refer to another move.
_TURN_EXPRESSION = _before(
    r"(?:(?:wait(?:s|ed|ing)?[ \t]+)?for[ \t]+the[ \t]+(?:tide|wind)[ \t]+to"
    r"|(?:see|saw|watch(?:es|ed|ing)?|feel|felt)[ \t]+the[ \t]+(?:tide|wind))"
    r"|(?:do(?:es|ing|ne)?|did)[ \t]+(?:me|you|him|her|us|them|the[ \t]+[a-z-]+)[ \t]+a[ \t]+good"
    r"|(?:(?:a|the)[ \t]+)?hairpin"
)
_TURN_IDIOM = _after(r"of[ \t]+phrase|in[ \t]+the[ \t]+weather")
_ROTATION_QUESTION = _before(rf"(?:{_MODAL}|do|does|did)[ \t]+(?:it|{_MECHANISM})(?:[ \t]+{_MODIFIER}){{0,2}}")
_ROTATION_PREDICATE = _after(r"again|over|freely|slowly|smoothly|at[ \t]+all(?=[ \t]*\?)")
_DRIVEN_PART = _before(
    rf"(?:mak(?:e[sd]?|ing)|made|lets?|letting)[ \t]+(?:it|them|{_MECHANISM}|the[ \t]+mechanism)"
)
# The object changes colour. A player marker or a change to the board
# on someone's turn does not supply the same subject and verb.
_LIT_OBJECT = _before(
    r"(?:mak(?:e[sd]?|ing)|made|saw|watched)[ \t]+the[ \t]+(?:sky|clouds?|dust|water|leaves|sea|snow)"
    r"(?:[ \t]+(?:between|around|above|below)[ \t]+(?:them|us|him|her))?"
)
_CHANGE_OF_COLOUR = _after(
    r"(?:(?:slow|bright|pale|dark|soft)[ \t]+(?:and[ \t]+)?)?"
    r"(?:gold(?:en)?|silver|red|green|blue|pink|orange|yellow|white|black|grey|gray|brown|purple)"
)
# In these phrases the mechanism or the route is grammatical evidence
# for this occurrence. The presence of a key elsewhere would not suffice.
_MECHANICAL_TWIST = _before(
    rf"(?:{_MECHANISM}|the[ \t]+mechanism)[ \t]+(?:gave|gives?|answered[ \t]+with)"
    r"[ \t]+(?:a|one)[ \t]+(?:slow|quick|sharp|slight|stiff|grinding|jerky)(?:[ \t]+grinding)?"
)
_MEASURED_TWIST = _before(
    rf"{_MECHANISM}[ \t]+(?:gave|gives?)(?:[ \t]*[,—–:][ \t]*|[ \t]+)"
    r"(?:a|one)[ \t]+(?:full|complete|grinding|slow|quick|sharp|slight|stiff|jerky)"
)
_LOCK_LOCATION = r"(?:in|inside)[ \t]+(?:a|the|its)[ \t]+(?:(?:old|rusty|brass|iron)[ \t]+)?lock"
_KEY_IN_LOCK = _after(rf"it[ \t]+{_LOCK_LOCATION}")
_LOCK_POSITION = _after(_LOCK_LOCATION)
_LOCK_ANGLE = _before(r"(?:use[sd]?|using)[ \t]+(?:one|a)[ \t]+(?:quarter|half|full|complete)")
# In “the wheel gave one full turn to the winner”, the recipient
# follows the unit. A direction or a mechanical purpose is independent.
_COMPETITOR = (
    rf"(?:{_TURN_DETERMINER}[ \t]+)?(?:[a-z-]+[ \t]+){{0,2}}"
    r"(?:winners?|participants?|contestants?|teams?|opponents?|champions?|players?)"
)
_AWARD_RECIPIENT = _after(
    rf"(?:to|for)[ \t]+(?!{_TURN_DETERMINER}[ \t]+(?:left|right)\b)"
    rf"(?:one[ \t]+of[ \t]+)?(?:him|her|me|you|us|them|each|everyone|anyone|both"
    rf"|(?-i:[A-Z][a-z]+)|{_COMPETITOR})"
)
# Only the purpose of the turn can imply an extra move. A music box
# starting to play again after the wheel turns is a separate event.
_PLAY_ADVERBS = rf"(?:[ \t]+(?:{_MODIFIER}|too|at[ \t]+last|[a-z-]+ly)){{0,2}}"
_EXTRA_PLAY = re.compile(
    rf"^(?:[ \t]+to|,?[ \t]+so(?:[ \t]+that)?[ \t]+"
    rf"(?:{_RESCUER}|(?-i:[A-Z][a-z]+)|{_COMPETITOR}){_PLAY_ADVERBS}[ \t]+{_MODAL})"
    rf"{_PLAY_ADVERBS}[ \t]+"
    rf"(?:replay\b|play(?:{_OBJECT_BOUNDARY}|[ \t]+(?:again\b|once[ \t]+more\b"
    rf"|another(?:{_OBJECT_BOUNDARY}|[ \t]+(?:round|game|match|hand|move)\b))))",
    re.I,
)
_LOCK_OPENED = _before(
    rf"(?:the|a)[ \t]+(?:door|lock|latch|bolt|key)[ \t]+(?:gave|yielded|clicked|released)"
    rf"[ \t]+on[ \t]+the[ \t]+{_ORDINAL_NUMBER}"
)
_DESTINATION = _after(
    r"(?:open(?:s|ed)?[ \t]+(?:on(?:to)?|into)|(?:led|leads?)[ \t]+to)[ \t]+(?:a|the|an)"
    r"[ \t]+(?:(?:narrow|wide|long|upper|lower|small)[ \t]+)?"
    r"(?:gallery|landing|corridor|hallway|passage|balcony|courtyard|alley|road|path)"
)
# A chess table can resolve a completed match described by its players.
# Never use the table by itself to allow an imperative like "End the game".
_CHESS_TABLE = re.compile(r"\b(?:playing[ \t]+chess|chessboard|chess[ \t]+board)\b", re.I)
_MATCH_END = _before(
    r"(?:we|they)(?:['’]ve|[ \t]+(?:have|had))?[ \t]+(?:finish(?:ed)?|conclud(?:e|ed))[ \t]+(?:our|their)"
)
_CHESS_RESIGNATION = _before(
    rf"(?:tipp(?:ed|ing)|knock(?:ed|ing)?)[ \t]+(?:over[ \t]+(?:the|{_POSSESSIVE})[ \t]+king"
    rf"|(?:the|{_POSSESSIVE})[ \t]+king[ \t]+over)(?:[ \t]+with[ \t]+(?:one|a)[ \t]+finger)?"
    r"(?:,|[ \t]+and)[ \t]+conced(?:e[sd]?|ing)[ \t]+the"
)
# A modifier can be part of an unquoted label ("Click Sharp Turn of Phrase").
# Test the possible starts of the adjective phrase without crossing a clause.
_IDIOM_MODIFIERS = re.compile(
    rf"\b(?=(?:(?!{_NOUN_BOUNDARY}\b)[a-z-]+[ \t]+){{1,4}}\Z)", re.I
)

# A direct handoff in dialogue needs a reason tied to a physical object.
# Neither a bare "Your turn" nor a command in a quoted label qualifies.
_DIALOGUE_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}
_HANDOFF = re.compile(rf"""(?:^|[\s,])(["'“‘]){_POSSESSIVE}[ \t]+$""", re.I)
_PLAY_CUE = r"(?:rounds?|bonus|points?|dice|moves?|timer|scores?)"
_HANDOFF_GAME = re.compile(rf"\b(?:{_PLAY_CUE}|roll)\b", re.I)
# A quoted "one more turn" can count a bend when the speaker is on
# stairs. Neither distant scenery nor quotation marks alone suffice.
_MORE_TURN = re.compile(r"""(?:^|(?<=\s))(["'“‘])one[ \t]+more[ \t]+\Z""", re.I)
_DIALOGUE_TAG = re.compile(
    r"""^,["'”’][ \t]+(?:she|he|they|I)[ \t]+(?:said|whispered|muttered|asked|called|murmured)\b""",
    re.I,
)
_STAIR_NOUN = r"(?:stairs?|stairwell|staircase|stairway|steps?|treads?)"
_STEPS = re.compile(rf"\b{_STAIR_NOUN}\b", re.I)
_AT_STAIRS = _after(r"(?:on|in|by|at)[ \t]+the[ \t]+(?:stairs?|staircase|stairway|stairwell)")
# Planks under a climber's feet are not playing boards.
_TABLETOP_CUE = (
    rf"(?:chess|pawns?|tokens?|cards?|games?|board|boards"
    rf"(?![ \t]+(?:under|beneath)[ \t]+{_POSSESSIVE}[ \t]+(?:bare[ \t]+)?feet\b))"
)
_TABLETOP = re.compile(rf"\b(?:{_TABLETOP_CUE}|roll(?:ed|ing|s)?)\b", re.I)
# A speech tag can separate two parts of a single utterance. Keep both
# quote pairs and a single speaker, not arbitrary intervening dialogue.
_SPEECH_TAG = (
    r"(?:she|he|they|I|the[ \t]+(?:(?:old|young)[ \t]+)?(?:woman|man|worker|girl|boy|guard|keeper)"
    r"|(?-i:[A-Z][a-z]+))[ \t]+(?:said|whispered|murmured|asked|called|muttered)"
)
_HANDOFF_BRIDGE = (
    rf"""[,.](?P<close>["'”’])[ \t]+{_SPEECH_TAG}[,.][ \t]+(?P<reopen>["'“‘])"""
)
# A question can be followed by its attribution before the answer.
# Do not search past arbitrary narration for a mention of a mechanism.
_ROTATION_ANSWER = re.compile(
    rf"""[ \t]+what\?(?P<close>["”’'])\s+(?:(?:{_SPEECH_TAG}|(?:a|the)[ \t]+voice[ \t]+(?:said|asked))"""
    r"(?:[ \t]+from[ \t]+(?:the[ \t]+(?:doorway|hall|stairs)|behind[ \t]+(?:him|her|them)))?"
    rf"(?:,[ \t]+(?:following[ \t]+{_POSSESSIVE}[ \t]+gesture|pointing[ \t]+at[ \t]+the[ \t]+door))?\.\s+)?"
    rf"""(?P<open>["“‘']){_MECHANISM}\b""", re.I,
)
_HANDOFF_REASON = re.compile(
    rf"^(?:[ \t]*,[ \t]+|{_HANDOFF_BRIDGE})(?:since|because)[ \t]+"
    r"(?:it(?:['’]s|[ \t]+is)|(?:you|I|we|they)[ \t]+(?:have|hold)|(?:he|she)[ \t]+(?:has|holds))"
    rf"[ \t]+(?:{_POSSESSIVE}|the)[ \t]+"
    rf"(?:{_ROTATING_PART}|rope|torch|lantern|map|compass|hammer)"
    r"(?:[ \t]+(?:that|which)[ \t]+[\w \t-]{1,48})?"
    r"""[,.!?]["'”’]""",
    re.I,
)

# An object pronoun alone is ambiguous ("save it"). Require an instrument
# or a hazard and the end of the phrase, never a slot, shortcut or filename.
_RESCUE = _after(
    r"(?:it|them|him|her|us|me|you)[ \t]+(?:"
    r"with[ \t]+(?:(?:a|the|some|an)[ \t]+)?"
    r"(?:soap|tar|plaster|glue|cement|rope|ladder|medicine|(?:fresh[ \t]+)?coat[ \t]+of[ \t]+paint)"
    r"|from[ \t]+(?:(?:the|a)[ \t]+)?(?:demolition|fire|flood|flames|drowning|collapse|ruin|wreckage)"
    rf"){_OBJECT_BOUNDARY}"
    rf"|{_POSSESSIVE}[ \t]+(?:breath|strength|voices?){_OBJECT_BOUNDARY}"
)
# "Save it" remains ambiguous without both a cost and a complete object.
# A person and a cost or injury are two objects ("save her a trip").
# A bare pronoun or a following save destination is not evidence.
_SPARED = _after(
    r"(?:me|us|you|them|him|her)[ \t]+(?:"
    r"(?:a|another)[ \t]+(?:(?:broken|bruised|cracked|fractured)[ \t]+(?:rib|arm|leg|wrist|ankle|bone)"
    r"|(?:long[ \t]+)?(?:walk|trip|journey|climb|drive)|lot[ \t]+of[ \t]+(?:time|work|trouble))"
    rf"|(?:the[ \t]+)?(?:trouble|effort)|(?:some[ \t]+)?(?:time|money|work))"
    rf"(?:{_OBJECT_BOUNDARY}|(?=[ \t]+(?:of|to|from|back|home|and[ \t]+money)\b))"
)
_RESCUE_ATTEMPT = _before(
    r"(?:try(?:ing)?|tried|tries|fight(?:s|ing)?|fought|struggl(?:e[sd]?|ing))[ \t]+to"
)
# "Trying to save it" can refer back to a building. Do not look
# through a later object ("the file", "my sketch", "another map").
_OBJECT_START = re.compile(
    rf"\b(?:a|an|the|this|that|another|some|its|{_POSSESSIVE})[ \t]+[a-z]", re.I,
)
_ENDANGERED = re.compile(rf"{_STRUCTURE}\b", re.I)
_STORAGE = re.compile(
    r"\b(?:files?|slots?|game|progress|document|software|menu|profile|data|settings|screen|checkpoint|disk|"
    r"quick[- ]?save|backup|app|photos?|images?|drafts?|recordings?|e-?mails?|notes?|videos?|spreadsheets?|"
    r"databases?|downloads?|bookmarks?|screenshots?|attachments?|webpages?|passwords?|code)\b"
    r"|\b[\w-]+\.[a-z][\w-]{0,11}\b", re.I,
)
# The nearer object need not have an article. "Opened Notes" and
# "opened report.txt" both interrupt a reference to a physical structure.
_OPENED_OBJECT = re.compile(
    r"\b(?:(?:open|edit|download|import|export|upload|attach|view|record)(?:s|ed|ing)?"
    r"|(?:creat|typ|chang|writ)(?:e[sd]?|ing)|cop(?:y|ies|ied|ying)|scan(?:s|ned|ning)?|wrote)"
    r"[ \t]+(?!it\b|them\b|up\b|out\b|back\b|down\b)[\w-]+", re.I,
)

_PRESERVATION_COST = _before(
    r"(?:(?:(?:it(?:['’]s|[ \t]+(?:is|was))|(?:is|was)[ \t]+it)[ \t]+)?"
    r"(?:well[ \t]+)?worth[ \t]+the[ \t]+(?:money|effort|trouble|expense|risk)"
    r"|(?:rais(?:e[sd]?|ing)|spend(?:s|ing)?|spent)[ \t]+(?:the|enough)[ \t]+(?:money|funds))"
    r"[ \t]+to"
)
_PRESERVED_OBJECT = _after(rf"it{_OBJECT_BOUNDARY}")

_TURN_VERB_PHRASE = (
    rf"gears?|wheels?|I|we|you|they|{_MODAL}(?:[ \t]+{_MODIFIER}){{0,2}}|[a-z]+n['’]t"
    rf"|(?:I|we|you|he|she|it|they)['’](?:ll|d)(?:[ \t]+{_MODIFIER}){{0,2}}"
    r"|(?:have|has|had|begins?|began|begun|beginning|start(?:s|ed|ing)?|tried|refused|managed)\s+to"
    # "The leaves turn" has a plant as its subject. Bare "leaves" can
    # also be a verb, as in "She leaves turn three with a bonus."
    r"|the(?:\s+(?:first|last|autumn|maple|oak))?\s+(?:leaves|maples|oaks|birches|aspens|trees)"
    r"|(?:do|did|does|could|would|will|can|must|should)\s+not"
    r"|(?:let|watch(?:ed)?|see|saw|feel|felt)\s+(?:it|them|him|her|something)"
    # An object followed by an infinitive ("one lock to turn"), or a
    # moving part as the subject of a verb ("watch the dome turn").
    rf"|(?:(?:press|tap|push|hit|touch)\s+(?:the|a)\s+)?{_ROTATING_PART}\s+to"
    rf"|(?:see|saw|seen|watch(?:ed|ing)?|hear|heard|feel|felt|let)\s+"
    rf"(?:(?:the|a|an|his|her|its|their)\s+)?(?:[a-z-]+\s+){{0,2}}{_ROTATING_PART}"
)
# Include the governing phrase in a possible UI label, so that
# "Press You can still turn it left" does not look like a standalone action.
_DIRECTED_VERB = _before(
    r"(?:(?:I|you|he|she|we|they)[ \t]+)?"
    # Other plural rotating parts also govern "turn it left". Keeping
    # the plural matters for "on a key turn it left the board".
    rf"(?:{_TURN_VERB_PHRASE}|{_ROTATING_NOUN}s"
    r"|(?:ask(?:ed|s)?|told|tell(?:s)?)[ \t]+(?:me|you|him|her|us|them)[ \t]+to"
    r"|(?:to|then|please|now|both|and|or|just|never|always|do|not)"
    r"(?:[ \t]+(?:slowly|carefully|gently|slightly))?|slowly|carefully|gently|slightly)"
)

_DEVICE = r"(?:lights?|lamps?|radio|tap|motor|engine|pump|generator|heater|fan|stove)"
_SETTING = r"(?:radio|volume|heat|music|lights?)"
_CLICK_TO = _before(r"(?:click(?:s|ed|ing)?|tap(?:s|ped|ping)?)[ \t]+to")
_SWITCH = _after(
    rf"(?:off|on)[ \t]+the[ \t]+{_DEVICE}|the[ \t]+{_DEVICE}[ \t]+(?P<back>back[ \t]+)?(?:off|on)"
    rf"|(?:up|down)[ \t]+the[ \t]+{_SETTING}|the[ \t]+{_SETTING}[ \t]+(?:up|down)"
)
# The person doing the action can be a pronoun ("heard her turn")
# or a noun phrase ("watched the two guards turn"). Retain the verb
# and its subject so a leading command still governs the entire phrase.
_ACTOR_WORD = rf"(?!{_NOUN_BOUNDARY}\b)[a-z][a-z-]*"
# "The first guard" can operate a pump. "Her first" and "her only"
# modify the turn itself, even though "first" and "only" can be adverbs.
_ACTOR = (
    rf"(?:me|you|him|her|us|them|(?:{_TURN_DETERMINER}[ \t]+)?"
    rf"(?:{_ACTOR_WORD}[ \t]+){{0,3}}(?!{_TURN_MODIFIER}\b){_ACTOR_WORD})"
)
_SUBJECT_PRONOUN = r"(?:I|you|he|she|it|we|they)"
_SUBJECT_MODAL = rf"(?:{_SUBJECT_PRONOUN}[ \t]+)?(?:{_MODAL}[ \t]+)?"
_ACTION_ADVERBS = rf"(?:[ \t]+(?!{_TURN_MODIFIER}\b)(?:{_MODIFIER}|carefully|gently)){{0,2}}"
_ACTION_OPERATOR = _before(
    rf"{_SUBJECT_MODAL}(?:hear(?:s|ing)?|heard|help(?:s|ed|ing)?|mak(?:es?|ing)|made"
    r"|have|has|had|having|lets?|letting|see(?:s|ing)?|saw|seen"
    rf"|watch(?:es|ed|ing)?|feel(?:s|ing)?|felt)[ \t]+{_ACTOR}{_ACTION_ADVERBS}"
)
_REQUEST_VERB = r"(?:(?:ask|remind|instruct|order|help|prompt|direct|request)(?:s|ed|ing)?|tell(?:s|ing)?|told)"
_SWITCH_REQUEST = _before(rf"{_SUBJECT_MODAL}{_REQUEST_VERB}[ \t]+{_ACTOR}[ \t]+to{_ACTION_ADVERBS}")
# In "they each turn off the light", "each" distributes the action
# over a subject. After "on" or "during" it modifies the turn instead.
_PLURAL_ACTOR = rf"(?:{_ACTOR_WORD}[ \t]+){{0,2}}(?:[a-z-]+s|men|women|children|people)"
_SWITCH_SUBJECT = _before(
    rf"(?:we|they|you|us|them|(?:the|both|{_CARDINAL}|{_POSSESSIVE})[ \t]+{_PLURAL_ACTOR})"
    rf"(?:[ \t]+{_MODAL})?[ \t]+(?:each|only|first|next)"
)
# A frequency can introduce the clause without "during". Do not
# consume an intervening subject ("every day they turn the lights on").
_TURN_FREQUENCY = _before(
    rf"(?:each|every|per)(?:[ \t]+(?!{_SUBJECT_PRONOUN}\b){_ACTOR_WORD}){{0,4}}"
)
# End the time adjunct before looking for an operator. In "every
# morning staff turn ...", neither the spelling of the subject nor
# the location of the device tells us what "every" modifies.
_FREQUENCY_OPERATOR = _before(
    rf"(?:each|every|per)(?:[ \t]+{_ACTOR_WORD}){{0,2}}[ \t]+"
    r"(?:[a-z-]*day|[a-z-]*time|morning|evening|afternoon|night|dawn|dusk|noon|week|month|year"
    r"|weekend|hour|minute|second|season|spring|summer|autumn|fall|winter|shift|break|occasion|visit)s?"
    rf"(?:[ \t]+{_ACTOR_WORD}){{1,4}}"
)
_AUTOMATIC_DEVICE = _before(
    rf"(?:{_TURN_DETERMINER}|these|those|both)[ \t]+(?:{_ACTOR_WORD}[ \t]+){{0,2}}"
    r"(?:lights|lamps|radios|taps|motors|engines|pumps|generators|heaters|fans|stoves)"
)
_POWER_STATE = _after(r"on|off")
_TURN_NOUN_END = _before(rf"per|{_TURN_DETERMINER}|{_TURN_MODIFIER}|{_NAMED_OWNER}")
_SPORT = r"(?:football|soccer|baseball|basketball|tennis|hockey|volleyball|cricket)"

_LEFT = {
    "turn": _before(
        r"at the|in|(?P<rotation>sharp|wide|gentle|left|right|wrong|sudden|quarter|half)"
        rf"|{_TURN_VERB_PHRASE}"
        r"|(?:above|below|around|beyond|past)\s+the"
    ),
    "level": _before(
        r"sea|eye|water|fuel|oil|ground|noise|shoulder|waist|street|upper|lower|flying|flew"
        r"|(?:voice|gaze|chin|head|tray|lamp|camera)(?:\s+(?:was|stayed|remained))?"
    ),
    "system": _before(
        r"emergency|backup|alarm|warning|electrical|navigation|solar|heating|security|school|legal"
        r"|ventilation|drainage|irrigation|nervous|immune|public transit"
        r"|clockwork|pulley|pumping|power|cooling|plumbing|wiring|hydraulic"
    ),
    "load": _before(
        r"heavy|light|full|cargo|truck|laundry|bear the"
        r"|(?:swing(?:s|ing)?|swung|(?:hoist|lift|lower)(?:s|ing|ed)?)"
        r"[ \t]+(?:the|a|its|their)"
    ),
    "player": _before(rf"record|cassette|piano|violin|guitar|flute|chess|{_SPORT}"),
    "game": _before(rf"chess|card|board|{_SPORT}"),
    "simulation": _before(r"storm|weather|flight|climate|computer"),
    "stats": _before(r"batting|pitching|season|match"),
}
_RIGHT = {
    "turn": _after(
        rf"{_DIRECTION}"
        r"|back|around|away|to\s+(?:face|look|see|speak|board|answer|drive|read)"
        r"""|it(?=$|[,.:;!?"'”’])|(?:it|them)\s+(?:over|a\s+(?:quarter|half)\s+turn)"""
        rf"|(?:it|{_STRUCTURE})[ \t]+into[ \t]+[a-z]+"
        r"|over\s+(?:the|a|his|her)\s+(?:note|page|letter|card|key|book|paper)"
        r"|(?:it|them)[ \t]+the[ \t]+rest[ \t]+of[ \t]+the[ \t]+way"
        r"|red|brown|yellow|green|pale|cold|dark"
        rf"|(?:(?:it|them)\s+)?{_ROTATION}"
        rf"|(?:the|a|his|her|their)\s+(?:(?:brass|old|rusty|iron|metal|wooden)\s+)?"
        rf"(?:{_ROTATING_PART}|corner)"
        r"|(?:in|of)\s+the\s+lock|at\s+the\s+wheel"
        r"|of\s+(?:the\s+)?(?:century|year|tide|events)|for\s+the\s+(?:worse|better)"
    ),
    "level": _after(r"with|ground|surface|floor"),
    "save": _after(
        r"for|lives|(?:a|his|her|their)\s+life|(?:their|our)\s+lives"
        r"|(?:the\s+)?(?:(?:remaining|enough|more|some|a[ \t]+little)\s+)?(?:fuel|water|oil|time|money)"
        rf"|the[ \t]+(?:old|family)[ \t]+photographs?(?:{_OBJECT_BOUNDARY}|(?=[ \t]+from\b))"
        rf"|{_STRUCTURE}(?:{_OBJECT_BOUNDARY}|(?=[ \t]+(?:from|before)\b))"
        r"|(?:the|a)\s+(?:child|boy|girl|baby|crew|ship|village)"
        r"|(?:his|her|their|our)\s+(?:mother|father|brother|sister|son|daughter|family|friend)"
        r"|(?:him|her|them)(?:\s+from|(?!\s+\w))"
    ),
    "load": _after(
        r"of\s+(?:bricks|wood|timber|coal|laundry|grain|cargo|hay)"
        r"|on[ \t]+the[ \t]+(?:roof|beams?|bridge|floor|supports?|axle|cables?)"
        r"|(?:the\s+|to\s+the\s+|onto\s+the\s+)?(?:cart|wagon|truck|van|boat|ship|cargo|crates|boxes)"
    ),
    "system": _after(r"of[ \t]+(?:pulleys|gears|ropes|pipes|valves|levers|canals|tunnels)"),
    "game": _after(rf"of\s+(?:chess|cards|{_SPORT}|checkers|tag|hide-and-seek)"),
    "restart": _after(r"(?:the\s+)?(?:engine|motor|generator|pump|boiler|machine)"),
    "quest": _after(r"for\s+(?:a\s+cure|the\s+truth|justice|knowledge|peace)"),
}
# Unquoted labels may contain a complete clause in either word order
# ("You can save ..." or "Can we save ..."). Require a predicate; a bare
# physical object in "press the lever to turn" is not a clause.
_LABEL_SUBJECT = rf"(?:(?:only|even)[ \t]+)?(?:{_RESCUER}|(?:(?:the|an?)[ \t]+)?[a-z][a-z-]*)"
_LABEL_AUXILIARY = rf"(?:{_MODAL}|do|does|did|(?:do|does|did)n['’]t)"
# Check for imperative context when a gesture takes a physical object.
# The subject of a statement can be arbitrarily varied ("they both",
# "we all", "the porters on the second floor").
# A direct imperative has no subject, even with negation or a step.
_GESTURE_ADVERB = rf"(?:{_MODIFIER}|sometimes|often|always|seldom|very|[a-z-]+ly)"
_GESTURE_ADVERBS = rf"(?:[ \t]+{_GESTURE_ADVERB}){{0,3}}"
_ORDER_PREFIX = re.compile(
    r"(?:[•*-][ \t]+)?"
    r"(?:(?:to[ \t]+(?:continue|proceed|confirm|begin|start|resume|advance|finish)"
    r"|(?:if|when|once)[ \t]+(?:ready|prompted|asked|necessary|required))[ \t]+)?"
    rf"(?:(?:do(?:n['’]t)?|and|or|{_STEP_WORD}|{_GESTURE_ADVERB})[ \t]+){{0,4}}"
    r"(?:(?:stop|continue|go[ \t]+ahead|proceed)[ \t]+and[ \t]+)?",
    re.I,
)
_REPORTED_AUXILIARY = _before(
    rf"(?:that[ \t]+)?(?:please[ \t]+)?(?:do(?:n['’]t)?"
    rf"|(?P<subject>{_SUBJECT_PRONOUN})(?:[ \t]+{_LABEL_AUXILIARY}|['’](?:ll|d))?){_GESTURE_ADVERBS}"
)
_INTERFACE_SOURCE = r"(?:screen|prompt|app|menu|panel|display|dialog|pop-?up|instructions?|message|interface|warning)"
_INTERFACE_NAME = rf"(?:{_INTERFACE_SOURCE}|dialog[ \t]+box|sign|label|button|icon|notice|banner|alert|tooltip)"
_INTERFACE_SUBJECT = _before(rf"{_INTERFACE_NAME}{_GESTURE_ADVERBS}")
_PERSONAL_MESSAGE = _before(rf"(?:{_POSSESSIVE}|{_NAMED_OWNER})[ \t]+message")
# A sign can be held by the speaker or merely locate that speaker.
# Keep the source of "the prompt on the screen" when peeling modifiers.
_SUBJECT_DESCRIPTOR = _before(
    r"(?:at|on|in|of|near|by|beside|behind|above|below|beneath|under|underneath|with|alongside|against|opposite"
    r"|in[ \t]+front[ \t]+of|next[ \t]+to|holding(?:[ \t]+up)?|held|carrying|carried|read(?:ing)?"
    r"|wearing|watching|facing|studying|touching|pointing[ \t]+to"
    # The speaker can be described by work on the object, even when
    # the object itself carries a second relative clause.
    r"|(?:who|that)(?:[ \t]+(?!(?:said|says?|told|knew|thought|asked|saw|heard|the|an?)\b)[a-z-]+){1,5})"
    rf"[ \t]+(?:(?:{_TURN_DETERMINER}|{_NAMED_OWNER})[ \t]+)?"
    rf"(?:{_ACTOR_WORD}[ \t]+){{0,3}}{_INTERFACE_NAME}{_GESTURE_ADVERBS}"
)
# A bare instrument reading has no label or action ("showed the current
# water level"). "Showed the words Check the Water Level" still has both.
_INSTRUMENT_READING = _before(
    r"(?:show(?:s|ed|n|ing)?|display(?:s|ed|ing)?|indicat(?:es?|ed|ing)|read(?:s|ing)?|said|says?)"
    r"[ \t]+(?:the[ \t]+)?(?:(?:current|present|actual)[ \t]+)?(?:water|oil|fuel|noise|sea)"
)
_LABEL_INFINITIVE = r"(?:be[ \t]+able|have|has|had|tr(?:y|ied|ies)|want(?:s|ed)?|need(?:s|ed)?)[ \t]+to"
_LABEL_TAIL = rf"(?:[ \t]+{_MODIFIER}){{0,2}}(?:[ \t]+{_LABEL_INFINITIVE})?"
_LABEL_CLAUSE = (
    rf"(?:(?:(?:{_LABEL_SUBJECT}[ \t]+)?{_LABEL_AUXILIARY}"
    rf"|(?P<inverted>{_LABEL_AUXILIARY}[ \t]+{_LABEL_SUBJECT})"
    rf"|{_LABEL_SUBJECT}['’](?:ll|d)){_LABEL_TAIL}|(?:{_LABEL_SUBJECT}[ \t]+)?{_LABEL_INFINITIVE})"
)
# An unquoted label can include an action before the object that
# establishes its ordinary meaning ("Click Keep the Camera Level").
# Match a governing verb, not arbitrary words after a physical gesture.
_POSITION_NAME = rf"the\s+(?P<place>{_ORDINAL_NUMBER}|north|south|east|west)"
_POSITION_WORD = r"(?:at|by|on|in|around|after|before|past|beyond|above|below|near)"
_LABEL_VERB = (
    r"(?:use|keep|hold|watch|play|start|find|show|view|open|close|read|check|inspect|examine"
    r"|adjust|measure|test|repair|fix|operate|install|activate|raise|lower|move|pick[ \t]+up|look[ \t]+at"
    r"|make|take|stop|pass|round|reach|approach|follow|lift)"
)
# A second action can share the label ("Use the key to turn..." or
# "Start the pump and raise..."). Never cross punctuation or a line.
_LABEL_ACTION = (
    rf"{_LABEL_VERB}"
    rf"(?:[ \t]+(?:(?!(?:and|or|to)\b)[a-z-]+[ \t]+){{1,3}}(?:to|and)(?:[ \t]+{_LABEL_VERB})?)?"
    rf"(?:[ \t]+(?:{_TOOL_OWNER}|an|this|that))?"
)
_HARDWARE_PART = (
    r"(?:(?:knob|rod|lever|arm|wheel|dial|handle|panel|valve|stick|button|cable|wire|board|unit)s?"
    r"|(?:switch|box)(?:es)?)"
)
_HARDWARE_CONTROL = rf"(?:button|control)s?(?:[ \t]+{_HARDWARE_PART})?"
_CONTROL_NOUN = r"(?:button|control|menu[ \t]+item|option|link|icon)s?"
# "Hold the level up" describes motion. "Hold the level-up button"
# names a control even when the hyphen is missing.
_LEVEL_UP_CONTROL = re.compile(
    rf"^(?:[ \t]+|[-‐‑])up[ \t]+(?:{_CONTROL_NOUN}|menu|prompt|screen|bonus|reward)\b", re.I
)
_UI_VERB = r"(?:(?P<gesture>press|tap|click|push|hit|touch)|select|choose|activate)"
_HARDWARE_MODIFIER = (
    rf"(?:{_STEP_WORD}|{_GESTURE_ADVERB}|(?:once|twice|(?:{_CARDINAL}|\d+)[ \t]+times)"
    r"(?:[ \t]+(?:more|in[ \t]+succession))?)"
)
# Keep inflected operations out of the imperative grammar: she can
# choose to do something or press a physical switch. An explicit label
# or an actual name after a click still describes a control.
_NARRATED_OPERATION = (
    r"(?P<narrated>(?:click|push|press|touch|select)(?:s|es|ed|ing)|tap(?:s|ped|ping)"
    r"|hit(?:s|ting)|chose[n]?|choos(?:es|ing)|activat(?:es|ed|ing))"
)
_UI_DETAILS = (
    # Prefer a location ("a click on the first turn") over treating
    # "on" as part of the command and "first" as an instruction step.
    r"(?P<on>on\s+)??(?:(?:the|an?)\s+)?"
    # Labels may include a short introduction before the word being checked.
    # A closed quote must not swallow the next sentence's physical action.
    # Read the complete object before looking for a caption. In
    # "control panel with the label ...", the label belongs to the panel.
    rf"(?P<target>(?:[\w-]+\s+){{0,3}}(?:{_HARDWARE_CONTROL}|{_CONTROL_NOUN})\b"
    # Apply the same modifiers for captioned and uncaptioned controls.
    rf"(?P<caption>(?:[ \t]+{_HARDWARE_MODIFIER}){{0,2}},?\s+"
    r"(?:labelled|labeled|marked|named|called|reading|saying|"
    r"(?:(?:that|which)\s+)?(?:say|read|show)s?|with\s+(?:(?:the|a|an)\s+)?"
    rf"(?:{_ACTOR_WORD}[ \t]+){{0,2}}(?:text|label|word|caption|inscription|legend|marking|message|instruction)s?))?"
    r"\s*[:：]?\s*)?"
    # A step can introduce a label with or without quotes. Steps inside
    # an open quote already belong to the quoted text.
    rf"(?P<step>{_STEP_WORD},?[ \t]+){{0,3}}"
    r"""(?P<quoted>"[^"\n]*|'[^'\n]*|“[^“”\n]*|‘[^‘’\n]*)?"""
)
# Keep the whole unquoted phrase together. The gesture before a bare
# verb can also be a noun ("a gentle push move the heavy load").
_LABEL_PHRASE = (
    rf"(?P<predicate>(?:{_LABEL_CLAUSE}[ \t]+)?(?:{_LABEL_ACTION}[ \t]+)?)"
    rf"(?:{_POSITION_WORD}[ \t]+(?:(?:{_POSITION_NAME}|the|an?)[ \t]+)?)?"
)
# Account for adjectives in labels such as "Click the Old System of Gears".
# Restrict this extension to nouns. An object before a verb can instead
# describe a physical action ("press the lever to turn the wheel").
_LABEL_MODIFIERS = (
    rf"(?:{_TURN_DETERMINER}[ \t]+)?(?:(?!(?:{_NOUN_BOUNDARY}|without|despite)\b)[a-z-]+[ \t]+){{0,4}}"
)
_UI_PREFIX = rf"\b{_UI_VERB}\s+{_UI_DETAILS}"
_UI_COMMAND = re.compile(_UI_PREFIX + rf"(?P<phrase>{_LABEL_PHRASE})$", re.I)
_UI_NOUN_COMMAND = re.compile(_UI_PREFIX + rf"(?P<phrase>{_LABEL_PHRASE}{_LABEL_MODIFIERS})$", re.I)
_COMMAND_START = re.compile(rf"\b(?:{_UI_VERB}|{_NARRATED_OPERATION})\s+{_UI_DETAILS}", re.I)
_ACTION_TITLE = re.compile(r"(?:(?:[A-Z][a-z-]+|the|a|an|in|of|to|on|with|for)[ \t]+){0,6}\Z")
# An unquoted request still introduces the label in "saw him click Tell
# Her to ...". The subject of "click" is not the subject of "Tell".
_EMBEDDED_REQUEST = re.compile(
    r"(?:ask|tell|remind|instruct|make[ \t]+sure|find[ \t]+out|check[ \t]+whether)\b", re.I
)
# Of the bare action words in _LABEL_VERB, "open" can also describe
# a result ("push open the gate"). An action like "press Start the
# Engine" remains a label even when the operator is named.
_GESTURE_RESULT = re.compile(r"open\b", re.I)
# Only an uncaptioned physical control can be part of a narrated action.
# A colon, "marked ...", or an interface-only noun still introduces a label.
# Match the whole object before looking for a conjunction. The first
# noun alone can be misleading in a control knob or a link in a chain.
_BARE_HARDWARE = re.compile(
    rf"(?:(?!{_CONTROL_NOUN}\b)[\w-]+[ \t]+){{0,3}}"
    rf"(?:{_HARDWARE_CONTROL}"
    r"|chain[ \t]+links?|links?[ \t]+(?:in|of|on)[ \t]+(?:[\w-]+[ \t]+){0,3}chains?)\b[ \t]*", re.I,
)
# A title and the initials following it belong to the next name. Do not
# consume a period after the surname or a standalone option like "A.".
_ABBREVIATED_TITLE = re.compile(
    r"\b(?:mr|mrs|ms|dr|prof|rev|capt|lt|gen|sgt|col|hon)\.(?:[ \t]*[a-z]\.)*(?=[ \t]+[a-z])", re.I
)
# Only a closing quote with an opening partner ends a quoted command.
# A trailing apostrophe alone can be a possessive ("the guards' captain").
_CLOSED_QUOTE = re.compile(r"""(?<!\w)(?:'[^\n]*?'|‘[^\n]*?’)(?!\w)|"[^"\n]*"|“[^”\n]*”""")
_HARDWARE_LINK = re.compile(
    rf"(?P<modifiers>(?:{_HARDWARE_MODIFIER}(?:[ \t]+|(?=,))){{0,2}})"
    r"(?:,|(?:and|or|but|to|then|that|which|so|when|while|as|until|before|after|on|in|at|by|beside|near|with|of"
    r"|under|above|below|beneath|behind"
    r"|(?:attached|connected|mounted)[ \t]+(?:to|on))\b)",
    re.I,
)
# Proximity to a screen does not make a control virtual. Its modifier
# or location must put the control itself on the interface.
_DISPLAY_SURFACE = (
    r"(?:screen|monitor|touchscreen|display|toolbar|menu|dialog|pop-?up|settings|app|interface|sidebar)"
)
_DISPLAY_PART = rf"(?:{_DISPLAY_SURFACE}|keyboard|window|page)"
_PLAY_OR_DISPLAY = re.compile(
    rf"\b(?:{_INTERFACE_NAME}|{_CONTROL_NOUN}|system|match(?:es)?|stages?|rewards?|levels?|turns?)\b", re.I,
)
# In "the key that turns the lock", turns is the predicate, not a
# reward or a count. Strip the relative verb only, not the whole reason.
_RELATIVE_ROTATION = re.compile(
    r"\b(?:that|which)[ \t]+(?:(?:can|could|will|still|actually)[ \t]+){0,2}turns?\b", re.I,
)
# A reported answer can span lines. Apostrophes within words and
# plural possessives ("the guards' platform") do not close the answer.
_REPLY_MARK = re.compile(r"""["'“”‘’]""")
_REPLY_APOSTROPHE = re.compile(r"(?<=\w)['’](?=\w)")
_POSSIBLE_POSSESSIVE = re.compile(r"(?<=s)['’](?=\s+\w)", re.I)
# The speaker can be named or described. Do not depend on a list of
# speech verbs to identify narration after "the gears' she replied".
_NARRATOR_SUBJECT = re.compile(
    rf"\s+(?:(?i:{_SUBJECT_PRONOUN}|(?:the|an?)[ \t]+[a-z-]+)|[A-Z][\w-]*)[ \t]+\w"
)
# A count can measure a physical movement or a game resource. Check
# the object being rotated or the direction of this specific count.
_ROTATION_ACT = _before(
    rf"(?:{_GIVE_ROTATION}|turn(?:s|ed|ing)?|rotat(?:es?|ed|ing))[ \t]+(?:it|{_MECHANISM})"
)
_ROTATION_STEP = re.compile(r"(?:^|[.,;!?]|\b(?:and|then|needs?|requires?))[ \t]*\Z", re.I)
_ROTATION_UNIT = _after(rf"{_ROTATION}|back|to[ \t]+(?:the[ \t]+)?(?:left|right)|of[ \t]+{_MECHANISM}")
# A screen can be a door and a button can belong to a coat. Require
# a display location, an actual operation or a caption for such nouns.
_CONTROL_CAPTION = r"(?:start|continue|next|back|save|load|restart|play|end|quit|pause|resume)"
_INTERACTION = re.compile(
    r"\b(?:menu|dialog[ \t]+box|pop-?up|interface|tooltip|on-?screen"
    rf"|games?|bonuses|bonus|scores?|dice|rewards?|to[ \t]+win{_OBJECT_BOUNDARY}"
    rf"""|["'“‘]?{_CONTROL_CAPTION}["'”’]?[ \t]+{_CONTROL_NOUN}"""
    rf"|{_CONTROL_NOUN}[ \t]+(?:labelled|labeled|marked|named|called|reading|saying))\b", re.I,
)
_RESOURCE_ACTION = re.compile(
    # A token of respect and a card from home are not game actions.
    r"\b(?:(?:spend(?:s|ing)?|spent|(?:us|mov|receiv|choos)(?:es?|ed|ing)|chose|won|wins?"
    r"|(?:collect|gain|claim|earn|award|play|pick|discard)(?:s|ed|ing)?|deals?|dealt|draws?|drew)"
    rf"[ \t]+(?:{_TURN_DETERMINER}[ \t]+)?(?:(?:{_CARDINAL}|\d+)[ \t]+)?"
    r"(?:(?:extra|more|next|remaining|playing)[ \t]+)?(?:tokens?|cards?)(?![ \t]+of\b)"
    rf"|(?:{_CARDINAL}|\d+)[ \t]+rounds?"
    r")\b", re.I,
)
_CONTROL_OPERATION = re.compile(
    rf"\b(?:{_UI_VERB}|{_NARRATED_OPERATION})[ \t]+(?:on[ \t]+)?(?:the[ \t]+)?"
    rf"""["'“‘]?{_CONTROL_CAPTION}\b""", re.I,
)
# A second turn in an answer can itself be literal ("Give it a
# quarter turn"). Check for a game instruction, not another bare verb.
_REPLY_TURN = re.compile(
    rf"\b(?:(?P<count>(?:{_CARDINAL}|\d+)[ \t]+(?:(?:more|whole|full|complete)[ \t]+)?turns?)"
    r"|(?:extra|bonus|free|remaining|unused|available)[ \t]+turns?"
    rf"|(?:your|this|next|extra|last|final)[ \t]+turn|the[ \t]+turn(?![ \t]+of[ \t]+{_MECHANISM}\b)"
    r")\b", re.I,
)
# Read the complement of a physical gesture. An explicit label or a
# control noun elsewhere in the same answer is still checked on its own.
_GESTURE_PART = re.compile(
    r"(?:click(?:s|ed|ing)[ \t]+back[ \t]+into[ \t]+place"
    r"|(?:(?:push|press|touch)(?:es|ed|ing)?|tap(?:s|ped|ping)?|hit(?:s|ting)?)[ \t]+"
    r"(?:the[ \t]+(?:end|back)[ \t]+(?:[a-z]+ly[ \t]+)?"
    r"(?:of|into|against|under|onto|through|towards?|in|down|up)"
    r"|back[ \t]+(?:until|against|with|on|into|towards?|under|through|from|as|while|before|when|the|[a-z]+ly)))\b",
    re.I,
)
_LEVEL_INTERFACE = re.compile(
    rf"\b(?:{_CONTROL_NOUN}|{_INTERFACE_NAME}|game|difficulty|selector|settings|score|ranking|rewards?|"
    r"bonuses|bonus|skill|upgrade|unlocked|progress|level|stage)\b", re.I,
)
_DISPLAY_MODIFIER = re.compile(rf"\b(?:on-?screen|virtual|{_DISPLAY_PART})\b", re.I)
_DISPLAY_POSITION = (
    # The control may be in a named region of the display. Do not
    # extend the match to an unrelated object beside the display.
    rf"(?:on|in|at|within|inside)[ \t]+"
    # Match a region of the picture, not an arbitrary part of the
    # device. A bezel, back or base can carry a physical button.
    rf"(?:(?:{_TURN_DETERMINER}[ \t]+)?(?:{_ACTOR_WORD}[ \t]+){{0,3}}"
    r"(?:(?:top|bottom|upper|lower)[-‐‑])?"
    r"(?:top|bottom|left|right|middle|cent(?:er|re)|corner|side|edge|half|region|area|section|pane|quadrant)"
    r"[ \t]+of[ \t]+)?"
    rf"(?:{_TURN_DETERMINER}[ \t]+)?"
    rf"(?:{_ACTOR_WORD}[ \t]+){{0,3}}"
)
_DISPLAY_LOCATION = re.compile(rf"{_DISPLAY_POSITION}{_DISPLAY_PART}\b", re.I)
# In an ordinary scene the panel itself can be opened with a key. The
# action must be located on the panel or inside a display. A window
# or page alone is ambiguous, and "screen" may modify "door".
_INTERFACE_POSITION = re.compile(
    rf"\b{_DISPLAY_POSITION}(?:{_DISPLAY_SURFACE}(?:[ \t]+(?:window|page))?|control[ \t]+panel)\b"
    rf"(?:{_OBJECT_BOUNDARY}|(?=[ \t]+(?:{_NOUN_BOUNDARY}|{_SUBJECT_PRONOUN}|where|that|which|above|below)\b))", re.I,
)
# "Click the icon to save ..." identifies the action. In "he clicked
# the icon while she tried to save ...", the rescue has its own subject.
_NEW_SUBJECT = re.compile(
    r"(?:\b(?:while|after|before|as|when|whenever|whereas|although|though|but|then|(?P<joint>and)|yet"
    r"|because|since|once|until)|,[ \t]+for"
    # "So Mara ran ..." reports a consequence. "So (that) Mara could
    # ..." and "so as to ..." specify the purpose of the control.
    rf"|\bso(?![ \t]+(?:that|as|{_ACTOR}[ \t]+{_MODAL})\b))[ \t]+"
    # Look for another subject and predicate ("Mara ran", "the men
    # came"). A modifier or a continuing action ("and hold down" or
    # "while trying to") does not supply another subject.
    # Names such as Lily and King also end in -ly or -ing. Restrict
    # the suffix heuristic to lowercase words, and keep UI verbs intact.
    # "And then have Mara ..." is another directive, not an actor
    # named Have. Its object can be a full name or a pronoun.
    rf"(?:{_SUBJECT_PRONOUN}|(?!(?:{_UI_VERB}|{_LABEL_VERB}|{_MODIFIER}|{_REQUEST_VERB}"
    r"|let|have|get|allow|enable|invite|teach|(?-i:[a-z-]+(?:ly|ing)))\b)"
    rf"{_ACTOR}[ \t]+{_ACTOR_WORD})\b", re.I
)
# "While carrying a load" has no repeated subject. "While trying to
# save ..." can still be the purpose of the control.
_ACCOMPANYING_ACTION = re.compile(
    r"(?:(?:\b(?:while|before|after|when|upon)|,)[ \t]+"
    r"(?:(?:still|also|[a-z-]+ly)[ \t]+){0,2}[a-z-]+ing\b(?![ \t]+to\b)"
    r"|\b(?:without|despite|in[ \t]+spite[ \t]+of)[ \t]+(?:(?:even|ever|still|[a-z-]+ly)[ \t]+){0,2}[a-z-]+ing\b)",
    re.I,
)
# A detached noun phrase describing the actor can follow a gesture:
# "..., (with) the heavy load resting on his shoulders". Explicit
# captions and the outer command are checked before using this cue.
_ABSOLUTE_PHRASE = re.compile(
    rf",[ \t]+(?:with[ \t]+)?(?:{_TURN_DETERMINER}|these|those)[ \t]+", re.I,
)
# "To help Mara and John ..." coordinates two recipients. An earlier
# infinitive on its own does not govern a later "and Mara ran ...".
_JOINT_RECIPIENT = _before(
    rf"(?:to[ \t]+(?:{_REQUEST_VERB}|let|allow|enable|make|have|give|invite|teach)"
    rf"|(?P<shared>so[ \t]+that))[ \t]+{_ACTOR}"
)
# The second person can also start a fresh clause after "to help Mara".
_PAST_VERB = r"(?:[a-z-]+ed|ran|came|went|stood|began|fell|drove|rose|had|was|were|did|took|left)"
# With no complement, a word ending in s before the examined verb can
# just be the last plural recipient ("and her two brothers turn ...").
_PRESENT_VERB = (
    rf"[a-z-]+s(?=[ \t]+(?:{_TURN_DETERMINER}|me|him|us|them|[a-z-]+ing)\b"
    # Direction or manner may intervene before the purpose infinitive.
    r"|(?:[ \t]+(?!(?:and|but|or)\b)[a-z-]+){0,6}[ \t]+to\b)"
)
_FINITE_VERB = rf"(?:{_PAST_VERB}|{_MODAL}|is|are|have|has|{_PRESENT_VERB})"
_PERSON_PREDICATE = _after(_FINITE_VERB)
_COUNTED_RECIPIENT = re.compile(
    rf"and[ \t]+(?:{_TURN_DETERMINER}[ \t]+)?(?:{_CARDINAL}|\d+|several|many|both)[ \t]+"
    rf"(?:{_ACTOR_WORD}[ \t]+){{0,2}}[a-z-]+s[ \t]+to\b", re.I,
)
_PREDICATE_STARTED = re.compile(rf"\b(?:{_MODAL}|is|are|has|had|were|was)\b", re.I)
_INDEPENDENT_ACTION = re.compile(
    rf"and[ \t]+(?:{_TURN_DETERMINER}[ \t]+)?(?!{_TURN_DETERMINER}\b){_ACTOR}[ \t]+{_FINITE_VERB}\b", re.I,
)
# Subordinate clauses can specify when to execute an instruction.
# A different actor moving away for another purpose supplies independent
# action ("Wait while Lily went to ..."), unlike "Wait until you can ...".
_REPORTED_CONDITION = re.compile(
    r"\b(?:while|when|until|before|after|once|whenever|as|because|since|though|although)\b", re.I,
)
# A reported instruction extends to the next actual narrative
# predicate. Joined imperatives are not a subject and verb, even when
# capitalized ("and Ensure Mara Keeps ...").
_NARRATION_RESTART = re.compile(
    r"(?P<pause>,[ \t]+)?\b(?P<link>but|yet|and(?:[ \t]+then)?|then)[ \t]+"
    rf"(?:{_SUBJECT_PRONOUN}|(?:{_TURN_DETERMINER}[ \t]+)(?:{_ACTOR_WORD}[ \t]+){{0,2}}{_ACTOR_WORD}"
    # "Get started" and "stay focused" contain a linking verb and
    # participle, which by themselves are not a subject and past verb.
    rf"|(?!(?:be|get|stay|keep|remain|feel|look|seem|become|{_UI_VERB}|{_LABEL_VERB}|{_REQUEST_VERB})\b)"
    rf"(?:(?:dr|ms|mr|mrs)[ \t]+)?{_ACTOR_WORD})[ \t]+{_FINITE_VERB}\b", re.I,
)
_OTHER_ACTIVITY = re.compile(
    rf"while[ \t]+(?!{_SUBJECT_PRONOUN}\b){_ACTOR}[ \t]+"
    r"(?:ran|went|came|hurried|rushed|drove|left|walked)[ \t]+to\b", re.I,
)
# A mechanical action can give rise to another ("press the switch to
# turn on the lamp"). This is different from an explicit label or icon.
_MECHANICAL_PURPOSE = re.compile(
    rf"(?:[a-z-]+[ \t]+){{0,2}}(?:{_ROTATING_PART}|switch|pedal)[ \t]+(?:to|and)[ \t]+"
    # A comma and "then" can also separate a completed gesture from
    # the next physical action ("Tap the rail, then ...").
    r"|(?:[a-z-]+[ \t]+){0,3}[a-z-]+,[ \t]+(?:and[ \t]+)?then[ \t]+",
    re.I,
)
_INTERFACE_REQUEST = _before(
    rf"(?:{_INTERFACE_SOURCE}"
    rf"(?:[ \t]+{_MODAL})?[ \t]+{_REQUEST_VERB}(?:[ \t]+{_ACTOR})?"
    r"|us(?:e[sd]?|ing)[ \t]+(?:the[ \t]+)?(?:[a-z-]+[ \t]+){0,2}"
    rf"(?:{_CONTROL_NOUN}|keyboard|mouse|pointer|cursor|trackpad|controller|touchscreen))"
    rf"[ \t]+to{_ACTION_ADVERBS}"
)
# Join a parenthetical interruption before deciding whether a gesture
# starts a command. Take the last pair of commas so an opening time or
# place ("At dawn, she would, of course, ...") keeps its own boundary.
_GESTURE_ASIDE = re.compile(
    r"""\([^()\n]*\)|—[^—\n]+—|–[^–\n]+–|,[^,;:\n“”"‘—()]+,(?=[^,]*\Z)"""
)
_INTERFACE_LOCATION = _before(
    r"(?:on|in|from|at|under|above|below|beside|via|through|after|within|inside)[ \t]+"
    r"(?:(?:the|an?|this|your)[ \t]+)?(?:[a-z-]+[ \t]+){0,3}"
    r"(?:screen|panel|toolbar|prompt|menu|dialog|pop-?up|window|settings|app|interface|page|warning|display|bar|console|instructions?)"
    rf"(?:[ \t]+{_STEP_WORD})?"
)
# A bare object of the gesture ("push of the button") must end before
# the clause. A label such as "marked ..." cannot be part of this object.
_GESTURE_OBJECT = re.compile(rf"[ \t]+(?:of|on|at|against)[ \t]+(?:[\w-]+[ \t]+){{0,4}}{_CONTROL_NOUN}[ \t]+", re.I)
_IMPERATIVE_DO = re.compile(r"^do(?:n['’]t)?\b", re.I)
# Reporting verbs introduce the instruction even without quotes or a
# colon. Only inspect the words immediately before the suspected command.
_REPORTING_VERB = (
    r"(?:(?P<report>(?:instruct|suggest|recommend|warn|request|report|ask)(?:s|ed|ing)?"
    r"|read(?:s|ing)?|say(?:s|ing)?|said|told"
    r"|(?:stat|announc|indicat|advis|writ|urg)(?:es?|ed|ing)|wrote|written)"
    r"|(?:display|print|flash|prompt)(?:s|ed|ing)?|show(?:s|ed|n|ing)?"
    r"|label(?:s|led|ed|ling|ing)?|mark(?:s|ed|ing)?|the[ \t]+words)"
)
_DIRECT_REPORT = re.compile(
    rf"\b(?P<source>{_INTERFACE_NAME}{_GESTURE_ADVERBS}[ \t]+)"
    # The subject may be located relative to a person or a physical
    # landmark. Keep "the screen" in "the screen on the wall said".
    r"(?:(?:(?:that|which)[ \t]+)?(?:(?:is|was|had[ \t]+been|has[ \t]+been)[ \t]+)?"
    r"(?:[a-z-]+ly[ \t]+)?"
    r"(?:(?:mounted|hanging|hung|fixed|posted|attached|located|placed|positioned|installed|standing|stood)"
    rf"[ \t]+(?:{_ACTOR_WORD}[ \t]+){{0,2}})?"
    r"(?:on|in|at|of|from|under|underneath|beneath|over|behind|beside|above|below|before|near|by|to"
    r"|next[ \t]+to|in[ \t]+front[ \t]+of)[ \t]+"
    rf"(?:{_TURN_DETERMINER}[ \t]+)?(?:{_ACTOR_WORD}[ \t]+){{1,4}}){{0,2}}?"
    rf"(?P<action>(?:{_MODAL}[ \t]+)?(?:{_REPORTING_VERB}|{_REQUEST_VERB}))\b", re.I,
)
# A display can show a scene or an object. Only remove the source as
# evidence of a command. The word still needs an ordinary sense, and
# explicit captions, instructions and gestures are checked separately.
_DISPLAY_VERB = re.compile(rf"(?:{_MODAL}[ \t]+)?(?:show(?:s|ed|n|ing)?|display(?:s|ed|ing)?)", re.I)
# A written object can be part of the picture. Require an attribution
# ("a note reading ...") or a command complement ("a reminder to ..."),
# not just the word "note" somewhere before the object being checked.
_DISPLAY_SOURCE = (
    rf"(?:{_CONTROL_NOUN}|{_INTERFACE_NAME}|words?|text|captions?|commands?|directions?|orders?|tips?|hints?"
    r"|(?:reminder|request|suggestion|recommendation|invitation|notification|instruction|prompt|warning)s?"
    r"|notes?|books?|letters?|inscriptions?|legends?|tasks?|objectives?)"
)
_DISPLAY_QUOTE = re.compile(r"""["“‘]|(?<!\w)'""")
# A style, size or location is not a speaker. An attributed quotation
# can instead be spoken by a person in a picture.
_PICTURE_SPEECH = re.compile(
    r"\b(?:say(?:s|ing)?|said|ask(?:s|ed|ing)?|tell(?:s|ing)?|told|repl(?:y|ies|ied|ying)"
    r"|(?:whisper|shout|call|murmur|yell|repeat|exclaim|answer|explain|announce|scream)(?:s|ed|ing)?"
    r"|speaking|spoke|crying|cried)"
    r"(?:[ \t]+(?:out|aloud|[a-z-]+ly)){0,2}"
    # Both direct objects ("telling Mara") and recipients ("saying
    # to her daughter") belong to the gesture of speaking.
    rf"(?:[ \t]+(?:(?:to|at|with)[ \t]+)?{_ACTOR}(?:[ \t]+and[ \t]+{_ACTOR})?)?"
    r"(?:[ \t]+(?:aloud|[a-z-]+ly)){0,2}[ \t]*[,:\-–—]?[ \t]*\Z", re.I,
)
_DISPLAY_TEXT = re.compile(
    r"""^["“‘'：:]|\b(?:label(?:l?ed)|marked|captioned)\b"""
    rf"""|\b{_DISPLAY_SOURCE}\b(?:[ \t]*["“‘':：]|[ \t]+(?:\Z|(?:(?:(?:that|which)[ \t]+)?"""
    r"(?:reads?|says?|said|shows?|asking|telling|instructing|saying|reading|requesting|reminding)"
    r"(?![ \t]+nothing[ \t]+(?:about|regarding|of)\b)"
    rf"|(?:(?:not|is|was|are|were|for[ \t]+{_ACTOR}|on[ \t]+how)[ \t]+)?to"
    rf"|against|please|wait|{_LABEL_VERB}|{_UI_VERB})\b))"
    rf"|\b{_DISPLAY_SOURCE}[ \t]+that[ \t]+{_ACTOR}[ \t]+"
    r"(?:must|should|shall|(?:needs?|have|has|ought|(?:is|are)[ \t]+required)[ \t]+to)\b"
    # A request can introduce its contents with "that she ...".
    # A note that she left beside a player is just an object.
    r"|\b(?:requests?|reminders?|warnings?|instructions?|orders?|prompts?|suggestions?|recommendations?)"
    r"[ \t]+that\b", re.I,
)
# Directed obligations are still part of an interface report after
# "and" or "then". Do not apply this to the speech of a human subject.
_DIRECT_REQUIREMENT = re.compile(
    r"\b(?:must|should|shall|ought[ \t]+to|(?:have|has|needs?|(?:is|are)[ \t]+required)[ \t]+to"
    r"|you[ \t]+(?:can|may|will))\b", re.I,
)
# Only an obligation with a direct addressee can stand on its own as
# screen text. A relative clause, explanation or dialogue can instead
# describe the people in a picture.
_DISPLAY_ADDRESSEE = re.compile(
    rf"(?:(?:{_TURN_DETERMINER}|{_CARDINAL})[ \t]+)?"
    r"(?:(?!(?:who|which|why|whether|how|where|that|because|as|since|[a-z-]+ing)\b)[a-z-]+[ \t]+){1,3}", re.I,
)
_DISPLAY_ORDER = re.compile(
    rf"(?:(?:please|{_STEP_WORD})[ \t]+)*(?:{_LABEL_VERB}|{_UI_VERB}|{_REQUEST_VERB}"
    rf"|wait|continue|do|don['’]t|turn|save|load|restart|raise|set|begin|end|try|you(?:[ \t]+{_MODAL})?)\b"
    # In "showed him how to ...", the display is the instructor.
    # In "showed John teaching Mara how to ...", John is the instructor.
    rf"|(?!(?:[a-z-]+[ \t]+){{1,3}}[a-z-]+ing\b)(?:{_ACTOR}[ \t]+)?"
    r"(?:how|where|when|whether)[ \t]+to\b", re.I,
)
_REPORTED_COMMAND = _before(
    _REPORTING_VERB
    + r"(?:[ \t]+(?:me|you|him|her|us|them|(?P<explicit>aloud"
    r"|(?:the|an?|this|these|its)[ \t]+(?:[\w-]+[ \t]+){0,3}"
    r"(?:following|words?|message|text|label|instructions?|command|operator|users?))))?"
)
# The same hardware can describe a location ("on the panel click ...")
# or the action itself ("with a button press ...").
_UI_LOCATION = _before(r"(?:on|in|at|inside|within|from|under|above|below|beside|via|through)")
_CONTROL_PART = re.compile(r"\b(?:screen|panel|button|control|bar|console|terminal|monitor|display)\b", re.I)
# A determiner can govern the gesture no matter what introduces the noun
# phrase ("despite a push", "at the sound of a click", "one push can").
# Don't borrow a determiner across a clause, instruction or UI location.
_GESTURE_BOUNDARY = (
    rf"(?:{_NOUN_BOUNDARY}|{_LABEL_AUXILIARY}|prompt|warning|menu|dialog|pop-?up|link|icon"
    r"|app|page|window|toolbar|sidebar|interface|settings|instructions?|players?|users?|is|are|was|were)"
)
_GESTURE_NOUN = _before(
    rf"(?:{_TURN_DETERMINER}|one|its|[a-z-]+['’]s)"
    rf"(?:,?[ \t]+(?:and[ \t]+)?(?:all[ \t]+but|(?!{_GESTURE_BOUNDARY}\b)[a-z][a-z-]*(?:['’]s)?))*"
)
_LABEL = re.compile(
    r"""^(?:-based\b|["'”’]?\s+(?:#?\d|(?:button|menu|counter|limit|number|order|timer)\b))""",
    re.I,
)
# Units can follow an ordinary noun or action. This only rules out a
# numbered label. The word still needs independent evidence of its sense.
_UNIT = (
    r"(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?"
    r"|secs?|mins?|hrs?|times?|feet|meters?|metres?|miles?|degrees?)"
)
_QUANTITY = _after(rf"\d+(?:[.,]\d+)?[ \t]+{_UNIT}")
# A number is normally a turn label. Keep the subject with the whole
# predicate so that both "Go to Turn 18" and button labels still fail.
_AGE_CONTEXT = _before(
    r"(?:I|you|he|she|we|they)(?:['’](?:ll|d))?"
    rf"|(?!(?:it|that|this)\b)[a-z-]+[ \t]+(?:{_MODAL}"
    r"|(?:am|is|are|was|were)[ \t]+(?P<coming>about|the[ \t]+(?:first|last|youngest|oldest))[ \t]+to)"
)
_AGE = _after(
    rf"[1-9]\d?|{_CARDINAL}|eleven|twelve|(?:thir|four|fif|six|seven|eigh|nine)teen"
    r"|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?"
)
_BIRTHDAY_DATE = _after(
    r"today|tomorrow|(?:this|next)[ \t]+(?:week|month|year|spring|summer|autumn|fall|winter)"
    r"|in[ \t]+(?:January|February|March|April|May|June|July|August|September|October|November|December)"
)

_TURN_QUANTITY = _after(
    rf"(?:{_CARDINAL}|\d+)(?:"
    rf"[ \t]+(?:{_UNIT}|(?:full[ \t]+)?revolutions?|{_ROTATING_PART})"
    r"|[ \t]+of[ \t]+(?:the|these|those|my|your|his|her|our|their)[ \t]+"
    rf"(?:[a-z-]+[ \t]+){{0,2}}(?:(?P<part>{_ROTATING_PART})|cards?|coins?|tiles?|stones?|books?)"
    r"|[-‐‑ \t](?:half|halves|thirds?|quarters?|fourths?|eighths?))"
)
_TURN_END = _after(r"(?:has |had )?ended|(?:is|was) (?:over|skipped)|begins?|expires?")
_TURN_COMMAND = _before(
    r"(?:(?P<maneuver>finish|pass|skip|end)|lose|restart|reset)"
    r"(?:\s+(?:the|a|your|this|their|his|her))?"
)
_NAVIGATION = _after(
    rf"{_DIRECTION}|around\s+(?:the|a)\s+(?:bend|corner|buoy|headland)"
    r"|(?:in|of)\s+the\s+(?:road|path|trail)"
)
_TURN_NUMBER = _after(_CARDINAL)
_NO_OPTION = _before(r"no(?: other)?")
_ONLY_OPTION = _before(r"only")
_ROUTE_POSITION = _before(_POSITION_NAME)
_NAMED_TURN = re.compile(rf"\b{_POSITION_NAME}[ \t]+turn\b", re.I)
_TABLETOP_MOVE = (
    r"(?:play(?:s|ed|ing)?[ \t]+(?:chess|(?:a|the)[ \t]+card)"
    rf"|mov(?:e[sd]?|ing)[ \t]+(?:a|the|{_POSSESSIVE})[ \t]+pawn"
    r"|(?:draw(?:s|n|ing)?|drew)[ \t]+"
    rf"(?:(?:{_TURN_DETERMINER}|{_CARDINAL}|\d+|some|several)[ \t]+)?"
    r"(?:(?:extra|more|additional|playing|top)[ \t]+)?cards?)"
)
_MOVE_INTERVAL = r"(?:during|on|in|for)"
_TURN_AFTER_MOVE = _before(rf"{_TABLETOP_MOVE}[ \t]+{_MOVE_INTERVAL}")
_POSSIBLE_MOVE = _before(rf"{_MOVE_INTERVAL}|mak(?:e[sd]?|ing)|made")
_MOVE_AFTER_TURN = re.compile(
    # A subordinate clause ("where playing chess was allowed") is
    # not the move taken on this turn.
    r"^,?[ \t]+(?!(?:where|when|while|as|before|after|since|until|because|although)\b)"
    r"(?:(?:the[ \t]+)?[a-z-]+[ \t]+)?(?:(?:can|may|must|will|was|is)[ \t]+)?"
    rf"(?:(?:[a-z]+ly|then|also)[ \t]+)?{_TABLETOP_MOVE}\b",
    re.I,
)
_TABLETOP_ACTION = re.compile(rf"\b{_TABLETOP_MOVE}\b", re.I)
_ROAD = re.compile(r"\b(?:road|path|trail)\b", re.I)
_ROUTE = re.compile(rf"\b(?:{_STAIR_NOUN}|road|path|trail)\b", re.I)
# Require a governing action for pronouns. "On her turn it ..." and
# "during the next turn its ..." introduce clauses, not moving objects.
_COUNTED_ROTATION = _after(
    rf"(?:it|them)[ \t]+(?:once|twice|{_CARDINAL}[ \t]+times)(?:[ \t]+(?:{_DIRECTION}|{_ROTATION})|{_OBJECT_BOUNDARY})"
    rf"|(?:it|them)[ \t]+(?:slowly|carefully|gently){_OBJECT_BOUNDARY}"
)
# A transitive verb, a causative or an infinitive can name a physical
# action even when there is no direction after "turn".
_CONTROLLED_MOTION = _before(
    r"(?:(?:want(?:s|ed)?|need(?:s|ed)?)[ \t]+(?:it|them)[ \t]+to"
    r"|(?:began|started|begins?|starts?),[ \t]+(?:at[ \t]+last|finally|slowly),[ \t]+to)"
)
_PHYSICAL_CHANGE = _after(
    r"one[ \t]+into[ \t]+the[ \t]+other"
    r"|(?:it|this|that|them)[ \t]+into[ \t]+(?:a|an|the)[ \t]+(?!game|reward|bonus|token|point|level|move)\w+"
    r"|(?:it|them)[ \t]+without[ \t]+(?:break|damag|crack|bend|touch)ing[ \t]+(?:it|them)"
)
# A round can name a match or describe a room. A word boundary alone
# cannot distinguish "in the round" from "in the round tower".
_MATCH_INTERVAL = _after(
    rf"(?:in|of|during)[ \t]+(?:a|the|our|their)[ \t]+(?:match|round|game)"
    rf"(?:{_OBJECT_BOUNDARY}|(?=[ \t]+(?:and|but|before|after|when|against|of)\b))"
)
_ASCENDING = _after(
    rf"as[ \t]+{_RESCUER}[ \t]+(?:climb|ascend|descend)(?:ed|s)?"
    rf"(?:(?P<route>[ \t]+(?:the|a|an)[ \t]+(?:[a-z-]+[ \t]+){{0,2}}{_STAIR_NOUN})|{_OBJECT_BOUNDARY})"
)
_REAL_WORLD = re.compile(r"^\s*in[ \t]+(?:real[ \t]+life|the[ \t]+real[ \t]+world)\b", re.I)
_OUTSIDE = re.compile(r"^\s*(?:back[ \t]+)?(?:outside|outdoors),", re.I)
_NEW_ROUTE = re.compile(
    rf"\b(?:another|a[ \t]+(?:different|new|separate))[ \t]+(?:[a-z-]+[ \t]+){{0,2}}"
    rf"(?:{_STAIR_NOUN}|road|path|trail)\b", re.I,
)
# A phone can light the actual instrument. Require a display relation
# ("on her phone" or "the tablet showed ...") for a device alone.
_DISPLAY_DEVICE = r"(?:computer|tablet|phone)"
_DEVICE_PREDICATE = (
    rf"{_DISPLAY_DEVICE}(?:['’](?:s|d|ll))?[ \t]+"
    rf"(?:(?:{_LABEL_AUXILIARY}|is|are|was|were|be|been|has|have|had|being|"
    r"still|now|also|already|just|always|[a-z-]+ly)[ \t]+){0,5}"
    r"(?:show(?:s|ed|n|ing)?|display(?:s|ed|ing)?)"
)
_VIRTUAL_SCENE = re.compile(
    rf"\b(?:{_DISPLAY_SURFACE}|virtual|on-?screen|on-?line|electronic|digital|"
    rf"{_DISPLAY_POSITION}{_DISPLAY_DEVICE}|{_DEVICE_PREDICATE}|"
    r"leaderboards?|rankings?|tournaments?)\b", re.I,
)
_ROUTE_RAIL = re.compile(r"^,?[ \t]+(?:the|a)[ \t]+(?:railing|handrail|banister)\b", re.I)
_RAIL_POSITION = _before(rf"at[ \t]+the[ \t]+(?:next|{_ORDINAL_NUMBER})")
_ONE_BEND = re.compile(r"""(?:^|(?<=\s))(["'“‘])one[ \t]+\Z""", re.I)
_RESUME_CLIMB = re.compile(
    rf"""^[ \t]+at[ \t]+a[ \t]+time,([”’"'])[ \t]+{_SPEECH_TAG},?[ \t]+and[ \t]+"""
    rf"started[ \t]+(?:up|down){_OBJECT_BOUNDARY}", re.I,
)
_SUCCESSIVE_BENDS = _before(r"with[ \t]+(?:each|every)")
_COUNT_BENDS = _before(r"count(?:s|ed|ing)?[ \t]+(?:each|every|the[ \t]+next)")
_ORDINAL_BEND = _before(rf"(?:tak(?:e[sn]?|ing)|took)[ \t]+the[ \t]+{_ORDINAL_NUMBER}")
_LIMITED_SIGHT = _after(r"in[ \t]+(?:the[ \t]+)?(?:dark|darkness|fog|mist)")
_ROTATE_IT = _after(r"(?:it|them)[ \t]+(?:again|slowly|carefully|gently|before|until|while|once|twice|further)")
_INTENDED_MOTION = _before(
    r"(?:(?:want|need)(?:s|ed|ing)?|tr(?:y|ied|ies|ying)|intend(?:s|ed|ing)?|meant)[ \t]+to"
)
_STEER = _after(
    r"(?:its|her|his|their)[ \t]+(?:nose|bow|stern|head|face|wheels?)"
    r"[ \t]+(?:towards?|away|back|around|into|to|from|north|south|west|east)"
)
# “Heard something turn inside” and “felt her fear turn into something
# else” need both the perception verb and the corresponding complement.
_HEARD_MOVEMENT = _before(r"(?:heard|hears?|felt|feels?)[ \t]+something")
_INSIDE = _after(r"inside")
_PERCEIVED_CHANGE = _before(
    rf"(?:feel(?:s|ing)?|felt|saw|watch(?:ed|es|ing)?)[ \t]+(?:the[ \t]+)?"
    rf"(?:{_POSSESSIVE}|[a-z]+['’]s)[ \t]+(?:{_ACTOR_WORD}[ \t]+){{0,2}}(?!{_TURN_MODIFIER}\b){_ACTOR_WORD}"
)
_CHANGE_RESULT = _after(r"into[ \t]+something")
_OBSERVED_ROTATION = _before(
    r"(?:watch(?:es|ed|ing)?|saw|seen?|hear|heard|feel|felt)[ \t]+(?:this|that|the)[ \t]+"
    r"(?:(?:old|new|brass|heavy|rusty|iron)[ \t]+)?(?:thing|machine|mechanism|device|engine|motor|ring)"
)
_TRIGGERED_MOTION = _before(
    r"(?:a|the|her|his|their)[ \t]+(?:(?:sudden|loud|soft|faint|sharp)[ \t]+)?"
    r"(?:sound|noise|knock|footsteps|voice|shout|whisper|cry|crash|scream)"
    r"(?:[ \t]+(?:from|at|on|behind|in|outside|inside)(?:[ \t]+the)?[ \t]+[a-z-]+)?"
    r"[ \t]+(?:made|makes?)[ \t]+(?:him|her|us|them|me|you)"
)
_TOWARD = _after(r"towards?|around|back|away|to[ \t]+(?:see|look|face)")
# A pause while climbing is tied to the route; "on each turn" alone
# remains a possible game instruction.
_PAUSE_ON_ROUTE = _before(
    r"(?:paus(?:e[ds]?|ing)|stop(?:s|ped|ping)?|rest(?:s|ed|ing)?)[ \t]+(?:at|on)[ \t]+(?:each|every)"
)

_ON_ROUTE = _before(
    r"(?:went|go(?:es|ing)?|start(?:s|ed|ing)?|walk(?:s|ed|ing)?|came|come|ran|run|climb(?:s|ed|ing)?)"
    r"(?:[ \t]+back)?[ \t]+(?:up|down|around)[ \t]+the"
)
# A later reference can omit "of the stairs" or "of the crank".
# Require a matching movement, not just scenery somewhere in the story.
_APPROACH_TURN = _before(
    rf"(?:(?:reach|approach)(?:es|ed|ing)?|mak(?:e[sd]?|ing)|made)[ \t]+the(?:[ \t]+{_ORDINAL_NUMBER})?"
)
_ROUTE_MOTION = re.compile(
    r"\b(?:towards?|up|down|along|(?:climb|ascend|descend)(?:s|ed|ing)?)"
    r"[ \t]+(?:a|the)(?:[ \t]+(?:steep|narrow|spiral|winding))?[ \t]+"
    rf"(?:{_STAIR_NOUN}|trail|road|path)\b", re.I
)
_HAND_ON_MECHANISM = re.compile(
    rf"\b(?:hands?|palms?|fingers?)(?:[ \t]+(?:was|were|still|rested|resting)){{0,2}}"
    rf"[ \t]+(?:on|around)[ \t]+{_MECHANISM}\b", re.I
)
_POSITION_INTRO = _before(_POSITION_WORD)
# A device after a complete time phrase can begin a new clause. Limit
# these extra prepositions to switching, not evidence of a road or bend.
_TURN_INTERVAL = _before(
    rf"{_POSITION_WORD}|during|throughout|within|until|since|following|through|for|upon"
    r"|(?:start|beginning|middle|end|course)[ \t]+of"
)
# A consequence can supply its own independent location. A direct object
# alone ("it left the stairwell") doesn't locate a mark or trace.
_RESULT_LOCATION = re.compile(
    r"\b(?:on|in|across|along|over|onto|upon|beside|through|down|up|by|off|near|of)[ \t]+"
    r"(?:[a-z-]+[ \t]+){0,4}(?:stairs?|staircase|stairway|stairwell|treads?|steps?|road|path"
    r"|trail|lane|bridge|highway|tracks?|rails?)\b",
    re.I,
)
_GAME_ACTION = re.compile(
    r"\b(?:moves?\s+(?:left|remaining)|remaining\s+moves?|extra\s+move|timer\s+(?:ran out|expired)"
    r"|(?:wins?|won|loses?|lost)\s+(?:the\s+)?(?:match|round)|(?:won|lost)\s+\d+\s+points?"
    r"|(?:spends?|spent|uses?|used|claims?|claimed|collects?|collected|earns?|earned)\s+"
    r"(?:(?:the|a|your|her|his|their)\s+)?bonus(?:es)?"
    r"|(?:rolls?|rolled|throw|threw)\s+(?:(?:the|a)\s+)?(?:die|dice)"
    # "A token of respect" and "a round of deliveries" are independent
    # phrases. Only use the bare reward or round as a game cue.
    rf"|(?:gain|claim|earn)(?:s|ed)?\s+(?:a|{_CARDINAL}|\d+)\s+tokens?{_OBJECT_BOUNDARY}"
    rf"|(?:start(?:s|ed)?|begins?|began|finish(?:es|ed)?)\s+the\s+(?:next\s+)?round{_OBJECT_BOUNDARY}"
    r"|(?:action|victory|skill)\s+points?)\b",
    re.I,
)


def _gesture_is_noun(lead: str) -> bool:
    if _REPORTED_COMMAND.search(lead) or not (noun := _GESTURE_NOUN.search(lead)):
        return False
    return not (_CONTROL_PART.search(noun[0]) and _UI_LOCATION.search(lead[:noun.start()]))


def _interface_subject(source: str) -> bool:
    # A location can describe the speaker ("the man beside the screen").
    while location := _INTERFACE_LOCATION.search(source) or _SUBJECT_DESCRIPTOR.search(source):
        source = source[:location.start()]
    return bool(_INTERFACE_SUBJECT.search(source) and not _PERSONAL_MESSAGE.search(source))


def _reported_instruction(lead: str) -> bool:
    """A speaker can report someone's intentions. An interface issues instructions."""
    auxiliary = _REPORTED_AUXILIARY.search(lead)
    if not auxiliary:
        return bool(_REPORTED_COMMAND.search(lead) and not _INTERFACE_LOCATION.search(lead))
    intro = lead[:auxiliary.start()]
    speech = _REPORTED_COMMAND.search(intro)
    if not speech:
        return False
    if not auxiliary["subject"] or not speech["report"] or speech["explicit"]:
        return True
    speaker = intro[:speech.start()]
    return not speaker.rstrip()[-1:].isalnum() or _interface_subject(speaker)


def _imperative_gesture(lead: str) -> bool:
    joined = _GESTURE_ASIDE.sub(" ", lead)
    prefix = re.split(r"""[.!?;:,()\n“”"‘—]|(?<!\w)['’]""", joined)[-1].lstrip()
    # "At the window" introduces a command only in instruction position.
    # In "she watched the man at the window touch ...", keep the actor.
    if location := _INTERFACE_LOCATION.search(prefix):
        prefix = prefix[:location.start()]
    return bool(_ORDER_PREFIX.fullmatch(prefix) or _reported_instruction(prefix))


def _describes_hardware(command: re.Match[str]) -> bool:
    """The actor can join a button press to another action or describe its location."""
    if not command["target"] or command["quoted"] or _DISPLAY_MODIFIER.search(command["target"]):
        return False
    obj = _BARE_HARDWARE.match(command.string, command.start("target"))
    if not obj or obj.end() < command.end("target"):
        return False
    link = _HARDWARE_LINK.match(command.string, obj.end())
    return bool(link and not _DISPLAY_LOCATION.match(command.string, link.end("modifiers")))


def _narration_resumes(content: str) -> bool:
    """Directly reported instructions need positive evidence of a new action."""
    if _OTHER_ACTIVITY.search(content):
        return True
    condition = _REPORTED_CONDITION.search(content)
    for action in _NARRATION_RESTART.finditer(content):
        if condition and condition.start() < action.start():
            # Preserve a list of people in a condition, including an
            # Oxford comma ("until Lily, Mara, and John can ...").
            if not action["pause"]:
                continue
            if action["link"].lower() == "and" and "," in content[condition.end():action.start()]:
                continue
        return True
    return False


def _independent_clause(tail: str) -> bool:
    for action in _NEW_SUBJECT.finditer(tail):
        # Titles often capitalize a participle ("Before Starting ...").
        # A name in the same position can have its own verb ("King ran").
        if gerund := _ACCOMPANYING_ACTION.match(tail, action.start()):
            if not _PERSON_PREDICATE.match(tail[gerund.end():]):
                continue
        if action["joint"] and (recipient := _JOINT_RECIPIENT.search(tail, 0, action.start())):
            # "So that Mara and John can ..." has a shared predicate.
            # "To help Mara and John runs ..." starts another action.
            if recipient["shared"] and not _PREDICATE_STARTED.search(recipient[0]):
                continue
            if _COUNTED_RECIPIENT.match(tail, action.start()) or not _INDEPENDENT_ACTION.match(tail, action.start()):
                continue
        return True
    return False


def _separate_action(command: re.Match[str]) -> bool:
    """A new subject can end a narrated gesture, but cannot end an explicit label."""
    if not command["target"] or command["caption"] or command["quoted"]:
        return False
    if command["target"].rstrip().endswith((":", "：")):
        return False
    # An actor may click while carrying a load. Inside a reported
    # instruction, "while carrying ..." still belongs to the instruction.
    tail = command.string[command.end("target"):]
    return _independent_clause(tail) or bool(_ACCOMPANYING_ACTION.search(tail) or _ABSOLUTE_PHRASE.search(tail))


def _join_titles(text: str) -> str:
    """Keep the words on both sides of an abbreviated title in the same clause."""
    return _ABBREVIATED_TITLE.sub(lambda title: title[0].replace(".", ""), text) if "." in text else text


def _depicts_scene(content: str) -> bool:
    """A picture needs no particular subject, article or number of people."""
    if not content or _DISPLAY_TEXT.search(content) or _DISPLAY_ORDER.match(content):
        return False
    if quote := _DISPLAY_QUOTE.search(content):
        return bool(_PICTURE_SPEECH.search(content, 0, quote.start()))
    requirement = _DIRECT_REQUIREMENT.search(content)
    return not requirement or bool(
        requirement.start() and not _DISPLAY_ADDRESSEE.fullmatch(content, 0, requirement.start())
    )


def _enclosing_command(lead: str, word: str = "", *, titled: bool = False) -> bool:
    """Keep the governing instruction when a label embeds a second clause."""
    lead = _join_titles(lead)
    # A previous prompt in a closed quotation does not own the next verb.
    clause = re.split(r"[.!?;\n”]", _CLOSED_QUOTE.sub(".", lead))[-1]
    # A screen can give instructions without saying "click". The person
    # beside the screen, or a subsequent independent action, is different.
    for report in _DIRECT_REPORT.finditer(clause):
        if not _interface_subject(clause[:report.end("source")]):
            continue
        if word == "level" and _INSTRUMENT_READING.match(clause, report.start("action")):
            continue
        content = clause[report.end():].lstrip()
        # Explicitly displayed words have the same scope as a label. A
        # conjunction inside those words cannot end the instruction.
        if _DISPLAY_VERB.fullmatch(report["action"]):
            # What a person in a picture has to do is not an order
            # from the screen. Look for a caption or a direct order.
            if _depicts_scene(content):
                continue
            return True
        if _DIRECT_REQUIREMENT.search(content) or content.startswith(('"', "'", "“", "‘")):
            return True
        if not _narration_resumes(content):
            return True
    for start in _COMMAND_START.finditer(clause):
        if start["narrated"]:
            if start["quoted"] or start["caption"]:
                return True
            if titled and _ACTION_TITLE.match(clause, start.end()):
                return True
            continue
        prefix = clause[:start.start()]
        if _EMBEDDED_REQUEST.match(clause, start.end()):
            return True
        if start["gesture"] and _gesture_is_noun(prefix) and not start["quoted"]:
            if not start["target"] or _GESTURE_OBJECT.fullmatch(clause, start.end("gesture"), start.end("target")):
                continue
        # In "saw her press the button and turn the key", check who
        # performs the gesture just as for a lever or a switch.
        if start["target"] or start["quoted"] or start["step"]:
            if not (_describes_hardware(start) or _separate_action(start)):
                return True
        elif (
            start["gesture"] and start["gesture"].lower() != "click"
            and _MECHANICAL_PURPOSE.match(clause, start.end())
        ):
            continue
        # "They choose to touch ..." has an actor. "Choose a way to
        # touch ..." and "Click Make Sure You Turn 18" are instructions.
        if _imperative_gesture(prefix) or _INTERFACE_REQUEST.search(prefix):
            return True
    return False


def _action_in_command(lead: str) -> bool:
    """A dependent action can still belong to a label or an interface request."""
    return bool(_imperative_gesture(lead) or _INTERFACE_REQUEST.search(lead) or _enclosing_command(lead))


def _is_ui_command(before: str, end: Optional[int] = None, *, allow_modifiers: bool = False) -> bool:
    # An exact clause takes precedence. In "only after a click do they
    # load the cart", "they" is the subject, never an adjective of "load".
    limit = len(before) if end is None else end
    command = _UI_COMMAND.search(before, 0, limit)
    if not command and allow_modifiers:
        command = _UI_NOUN_COMMAND.search(before, 0, limit)
    if not command:
        return False
    # A local check can stop before "she could" in "with a click she could
    # turn it left". Keep the clause when classifying the same gesture.
    if end is not None and command["gesture"]:
        command = command.re.match(before, command.start()) or command
    # An explicit label or a direct imperative still controls the verb.
    # "At the hairpin turn" can follow either the command "Click"
    # or the sound described by "she heard a click".
    gesture = (command["gesture"] or "").lower()
    physical_action = (
        not command["target"] and gesture != "click"
        and ((allow_modifiers and not command["predicate"]) or (gesture and _GESTURE_RESULT.match(command["predicate"])))
    )
    if _describes_hardware(command):
        return _action_in_command(before[:command.start()])
    if not gesture and not physical_action:
        return True
    # "Do we turn ...?" has a subject. "Do turn ..." is an instruction.
    if command["quoted"] or command["step"] or (not command["inverted"] and _IMPERATIVE_DO.match(command["phrase"])):
        return True
    if (command["on"] or command["target"]) and not _GESTURE_OBJECT.fullmatch(
        before, command.end("gesture"), command.start("phrase")
    ):
        return True
    lead = before[:command.start()]
    if _reported_instruction(lead):
        return True
    # "She saw him push the heavy load" describes a physical verb. Only
    # disambiguate the gesture here. The object must still independently
    # establish an ordinary word sense, and a control can name this action.
    if physical_action:
        return _action_in_command(lead)
    return not command["phrase"] or not _gesture_is_noun(lead)


def _sentence_sides(before: str, after: str) -> tuple[str, str]:
    # Keep incidental game and scenery cues local even when subject
    # reconstruction needs a longer prefix.
    left = re.split(r"[.!?\n]", _join_titles(before[-96:]))[-1]
    return left, re.split(r"[.!?\n]", _join_titles(after), maxsplit=1)[0]


def _game_action_in_sentence(before: str, after: str) -> bool:
    left, right = _sentence_sides(before, after)
    return bool(_GAME_ACTION.search(left) or _GAME_ACTION.search(right))


# A game action can merely supply context for an otherwise ordinary
# device operation. Keep direct sequences ("turn it on and roll ...").
_SEPARATE_EVENT = _before(
    r"having(?:[ \t]+(?:already|just|now|only|once|twice|[a-z-]+ly)){0,3}"
    r"|(?:when|whenever|before|after|while|once|until|since|as|because|if|though|although|unless|as[ \t]+soon[ \t]+as)"
    rf"[ \t]+{_ACTOR}{_ACTION_ADVERBS}"
)


# Points can also be locations on a surface. Require scoring or an
# explicit reward rather than treating a count as a score by itself.
_SCORE_AMOUNT = (
    rf"(?:\d+|a|an|{_CARDINAL}|eleven|twelve|(?:thir|four|fif|six|seven|eigh|nine)teen"
    rf"|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[ -]{_CARDINAL})?)"
)
# Treat the source and result of "turn X into Y" separately. Include
# modifiers in the result ("five extra tokens"), stopping before another
# action or purpose ("a bag for cards").
_RESOURCE_NOUN = r"(?:points?|bonus(?:es)?|cards?|tokens?|rewards?|scores?|moves?|levels?|xp)"
# Keep "a pair of extra tokens" together. A relative clause, a new
# subject or a separate purpose cannot change the result noun itself.
_RESULT_BOUNDARY = (
    rf"(?:{_NOUN_BOUNDARY}|{_SUBJECT_PRONOUN}|who(?:m|se)?|where(?:ver)?|which|how"
    r"|because|if|unless|so|although|though|since|once|without|beside|within|under|over)"
)
# A determiner after "of" belongs to the same phrase. Do not let the
# exception extend to "where she used the ..." or to a new sentence.
_PARTITIVE = rf"of(?:[ \t]+(?:all|both))?(?:[ \t]+(?:{_TURN_DETERMINER}|its|these|those))?\b"
_CONVERSION_WORD = rf"(?:{_NAMED_OWNER}|[a-z-]+|\d+)"
_RESULT_WORD = rf"(?:{_PARTITIVE}|(?!{_RESULT_BOUNDARY}\b){_CONVERSION_WORD})"
_CONVERSION = _after(
    rf"(?P<source>(?:{_TURN_DETERMINER}|these|those|{_SCORE_AMOUNT})(?:[ \t]+{_CONVERSION_WORD}){{1,6}}"
    rf"|it|this|that|them|{_RESOURCE_NOUN})[ \t]+into[ \t]+"
    rf"(?P<result>something|(?:the|{_SCORE_AMOUNT})(?:[ \t]+{_RESULT_WORD}){{1,6}}|{_RESOURCE_NOUN})"
)
_GAME_RESOURCE = re.compile(rf"\b{_RESOURCE_NOUN}\b", re.I)
_ORDINARY_RESOURCE = re.compile(
    r"\b(?:(?:survey|reference|compass|vantage|turning|meeting)[ \t]+points?"
    r"|points?[ \t]+of[ \t]+(?:light|interest|reference)"
    r"|(?:greeting|birthday|christmas|post|index|business|visiting|library)[ \t]+cards?"
    rf"|tokens?[ \t]+of[ \t]+(?:{_POSSESSIVE}[ \t]+)?(?:affection|respect|gratitude|thanks|appreciation)"
    r"|(?:dance|ballet|martial[ \t]+arts)[ \t]+moves?"
    r"|(?:musical|orchestral|film)[ \t]+scores?)\b", re.I,
)
_CRAFT_MATERIAL = re.compile(r"(?:the|those|these|an?|their|his|her)(?:[ \t]+old)?[ \t]+cards?", re.I)
_CRAFT_RESULT = re.compile(r"\b(?:collage|scrapbook|bookmark|decoration|mosaic)\b", re.I)


def _converts_resource(change: re.Match[str]) -> bool:
    source, result = change["source"], change["result"]
    if _GAME_RESOURCE.search(_ORDINARY_RESOURCE.sub("", result)):
        return True
    if _CRAFT_MATERIAL.fullmatch(source) and _CRAFT_RESULT.search(result):
        return False
    return bool(_GAME_RESOURCE.search(_ORDINARY_RESOURCE.sub("", source)))


# A roll can describe fog, sleeves or rope on a path. A number
# followed by a physical noun ("two barrels") isn't a dice result.
_ROLL_RESULT = (
    rf"roll(?:ed|ing|s)?[ \t]+(?:(?:a|an|the|{_POSSESSIVE})[ \t]+)?"
    rf"(?:(?:[a-z-]+[ \t]+){{0,2}}(?:dice|die|\d*d\d+)|doubles?|snake[ \t]+eyes"
    rf"|{_SCORE_AMOUNT}(?:[ \t]+(?:ones|twos|threes|fours|fives|sixes))?"
    rf"(?={_OBJECT_BOUNDARY}|[ \t]+{_NOUN_BOUNDARY}\b))"
)
_ROUTE_PLAY = re.compile(
    rf"\b(?:{_TABLETOP_CUE}|{_PLAY_CUE}|{_ROLL_RESULT}|"
    rf"""(?:{_UI_VERB}|{_NARRATED_OPERATION})[ \t]+(?:on[ \t]+)?["'“‘]?roll)\b""", re.I,
)
_POINT_VALUE = rf"(?:{_SCORE_AMOUNT}[ \t]+)?(?:(?:extra|bonus|additional|victory|action|skill)[ \t]+)?points?\b"
_REWARD = re.compile(
    r"\b(?:extra|bonus|additional|free)[ \t]+moves?\b"
    rf"|\b(?:worth|for)[ \t]+{_POINT_VALUE}"
    r"|\b(?:costs?|won|lost|wins?|winning|gave|giv(?:es?|ing)|(?:earn|gain|award|collect|grant|reward|credit)(?:s|ed|ing)?"
    r"|(?:receiv|scor|los)(?:e[sd]?|ing))"
    r"(?:[ \t]+(?:me|us|them|you|him|her|the[ \t]+team|(?-i:[A-Z][a-z]+)))?"
    r"(?:[ \t]+(?:with|a[ \t]+total[ \t]+of|an?[ \t]+extra))?"
    rf"[ \t]+{_POINT_VALUE}|[+][ \t]*\d+[ \t]+points?\b"
    # The amount can be the subject ("points were awarded") or
    # the result of a change to a score, on either side of the turn.
    # Adding survey points to a map is not an award. For "added",
    # require an explicit scoring destination even when a count is present.
    r"|\bpoints?[ \t]+(?:(?:was|were|are|is)[ \t]+)?(?:awarded|granted|deducted|credited)\b"
    r"|\bpoints?[ \t]+(?:(?:(?:was|were|are|is)[ \t]+)?added[ \t]+)?"
    rf"(?:to|towards?|from|off)[ \t]+(?:the|{_POSSESSIVE})[ \t]+(?:score|total)\b"
    rf"|\bscore[ \t]+(?:rose|fell|increased|dropped|went[ \t]+(?:up|down))[ \t]+(?:by[ \t]+)?{_POINT_VALUE}",
    re.I,
)


def _bubble_game(before: str, after: str) -> bool:
    return any(_GAME_ACTION.search(side) or _REWARD.search(side) for side in _sentence_sides(before, after))


def _switch_in_game_action(before: str, after: str) -> bool:
    return any(
        not _SEPARATE_EVENT.search(side, 0, action.start())
        for side in _sentence_sides(before, after)
        for action in _GAME_ACTION.finditer(side)
    )


def _has_turn_cost_or_command(before: str, after: str, cost: re.Match[str]) -> bool:
    return bool(
        cost["portion"] or _POSSESSIVE_TURN.search(before)
        or _is_ui_command(before, cost.start()) or _game_action_in_sentence(before, after)
    )


def _directed_turn(before: str, after: str, directed: re.Match[str]) -> bool:
    cue = _DIRECTED_VERB.search(before)
    if directed.group("ambiguous") and not (cue or _INSTRUCTION_START.search(before)):
        # "It left" begins a clause. Preserve independent noun/idiom
        # evidence ("a sharp turn", "in turn"). A position alone is
        # insufficient next to an explicit board, deck or table.
        cue = _LEFT["turn"].search(before)
        if _LEAVING_PLAY_AREA.match(after) and not (cue and cue.group("rotation")):
            return False
        if not cue and (position := _ROUTE_POSITION.search(before) or _SEQUENCE_BEND.search(before)):
            left, right = _sentence_sides(before, after)
            if _LEAVING_ROUTE.match(right) or _ROUTE.search(left) or _RESULT_LOCATION.search(right):
                cue = _POSITION_INTRO.search(before[:position.start()]) or position
        if not cue or _SPENT_TURN.search(before):
            return False
    if not cue and (label := _BEND_REFERENCE.search(before)) and _is_ui_command(before, label.start()):
        return False
    return not (_is_ui_command(before, cue.start() if cue else None) or _game_action_in_sentence(before, after))


def _ordinary_turn_expression(
    before: str, after: str, expression: Optional[re.Match[str]], cost: Optional[re.Match[str]]
) -> bool:
    if _game_action_in_sentence(before, after):
        return False
    reference = _BEND_REFERENCE.search(before)
    if reference and _GAME_TURN_QUALIFIER.search(reference[0]):
        return False
    if cost:
        # One can use a turn of phrase or wait for a change in the
        # weather. Spending a move or using part of it has a different sense.
        if cost["use"] and _TURN_IDIOM.match(after):
            return not (cost["portion"] or _is_ui_command(before, cost.start()))
        return bool((cost["wait"] or cost["use"]) and not _has_turn_cost_or_command(before, after, cost))
    anchor = expression or reference
    if anchor and _is_ui_command(before, anchor.start()):
        return False
    return not any(_is_ui_command(before, word.start()) for word in _IDIOM_MODIFIERS.finditer(before))


def _tabletop_turn(before: str, after: str, position: re.Match[str]) -> bool:
    """A move can use this turn. A chess game can also just be part of the scenery."""
    lead = before[:position.start()]
    # "Moved a pawn on the first turn" and "on the first turn she
    # moved a pawn" attach the move directly to this interval.
    possible = _POSSIBLE_MOVE.search(lead)
    if _TURN_AFTER_MOVE.search(lead) or (possible and _MOVE_AFTER_TURN.match(after)):
        return True
    # Only use an earlier game to disambiguate an otherwise ungrounded
    # move. A route described after the game supplies its own context.
    if not possible:
        return False
    left, right = _sentence_sides(before, after)
    if _ROUTE.search(left) or _ROUTE.search(right):
        return False
    games = list(_TABLETOP_ACTION.finditer(lead))
    return bool(games and not _ROUTE.search(lead, games[-1].end()))


def _source_window(text: str, start: int, limit: int) -> tuple[str, int]:
    """Bound the reference distance but retain the lead-in to its sentence."""
    first = max(0, start - limit)
    begin = max(0, first - 256)
    return text[begin:start], first - begin


def _tool_handling(before: str, after: str) -> Optional[re.Match[str]]:
    """Keep the verb with the tool when following a physical action."""
    if not _HANDLED.match(after):
        return None
    return _HANDLE_INSTRUMENT.search(before) or _CARRYING_TOOL.search(before) or _INSPECT_TOOL.search(before)


def _placed_instruments(recent: str, offset: int) -> list[re.Match[str]]:
    """Concrete placement and storage can identify an unnamed instrument."""
    placed = []
    for word in _LEVEL_INTERFACE.finditer(recent, offset):
        if word[0].lower() != "level":
            continue
        left = recent[max(0, word.start() - 256):word.start()]
        right = recent[word.end():word.end() + 96]
        verb = None
        if _WORK_SURFACE.match(right):
            verb = _PLACE_TOOL.search(left)
        elif _STORAGE_LOCATION.match(right):
            verb = _LEFT_TOOL.search(left)
        if verb and not (
            _LEVEL_PROGRESS.search(left) or _enclosing_command(left, "level")
            or _is_ui_command(left, verb.start(), allow_modifiers=True)
        ):
            placed.append(word)
    return placed


def _recent_instrument(text: str, start: int, after: str, *, indirect: bool = False) -> bool:
    """Resolve the last tool reference only up to a change of context."""
    # Returning to a previously named instrument can span several
    # paragraphs. Keep the shorter limits for ordinary handling.
    limit = 1536 if indirect else 1024
    if indirect and _RETURN_TO_TOOL.search(text[max(0, start - 96):start]):
        limit = 2048
    recent, offset = _source_window(text, start, limit)
    tools = list(_INSTRUMENT.finditer(recent, offset))
    if indirect:
        tools.extend(_INSTRUMENT_BUBBLE.finditer(recent, offset))
        tools.extend(_placed_instruments(recent, offset))
    if not tools:
        return False
    right = _sentence_sides("", after)[1]
    if _PLAY_LEVEL.search(right):
        return False
    for later in _LEVEL_INTERFACE.finditer(right):
        # Consecutive actions can refer to the same object in one sentence.
        if not indirect or later[0].lower() != "level" or not _tool_handling(
            right[:later.start()], right[later.end():]
        ):
            return False
    last = max(tools, key=lambda match: match.end())
    if indirect:
        begin = max(recent.rfind(mark, 0, last.start()) for mark in ".!?") + 1
        context = recent[begin:] + " " + right
        if _VIRTUAL_SCENE.search(context) or _TABLETOP.search(context) or _has_interaction(context):
            return False
        if _LEVEL_INTERFACE.search(recent, begin, last.start()) or _PLAY_LEVEL.search(recent, last.end()):
            return False
    # The same instrument may be read and then moved. A different,
    # unqualified level or the controls for one ends the reference.
    for cue in _LEVEL_INTERFACE.finditer(recent, last.end()):
        if indirect and cue[0].lower() == "level":
            left = recent[max(0, cue.start() - 256):cue.start()]
            tail = recent[cue.end():cue.end() + 96]
            if _DUE_BACK.match(tail) and _BORROWER.search(left):
                continue
            if _TOOL_ORIGIN.match(tail) and _previous_placement(recent, cue.start(), ownership=True):
                continue
            action = _tool_handling(left, tail)
            if action and not (
                _LEVEL_PROGRESS.search(left) or _enclosing_command(left, "level")
                or _is_ui_command(left, action.start(), allow_modifiers=True)
            ):
                continue
        if cue[0].lower() != "level" or not _READING.match(recent[cue.end():]):
            return False
    return True


def _reply_end(text: str, answer: re.Match[str]) -> Optional[int]:
    """Pair the answer with its own closing quote, never the next speaker's."""
    possible_end = None
    for mark in _REPLY_MARK.finditer(text, answer.end()):
        if mark[0] not in (answer["open"], answer["close"]):
            continue
        if _REPLY_APOSTROPHE.match(text, mark.start()):
            continue
        if mark[0] != answer["close"] or text[mark.end():mark.end() + 1].isalnum():
            break
        if _POSSIBLE_POSSESSIVE.match(text, mark.start()):
            # Prefer a definite close later in this answer. In its absence
            # allow a plural noun to end the reply before fresh narration.
            if _NARRATOR_SUBJECT.match(text, mark.end()):
                possible_end = mark.start()
            continue
        return mark.start()
    return possible_end


def _has_interaction(fragment: str) -> bool:
    """Use the same move, reward and control evidence inside and outside a reply."""
    cues = (
        _GAME_ACTION, _TABLETOP_ACTION, _REWARD, _RESOURCE_ACTION,
        _DIRECT_REPORT, _INTERACTION, _INTERFACE_POSITION,
    )
    if any(cue.search(fragment) for cue in cues):
        return True
    if any(command["target"] for command in _COMMAND_START.finditer(fragment)):
        return True
    return any(
        not _GESTURE_PART.match(fragment, operation.start()) for operation in _CONTROL_OPERATION.finditer(fragment)
    )


def _physical_reply(text: str, start: int, end: int) -> bool:
    """Read the answer from the original text, not the short word-sense window."""
    question = text[start - 1:start]
    answer = _ROTATION_ANSWER.match(text, end)
    if not answer or question != answer["open"] or _DIALOGUE_QUOTES[question] != answer["close"]:
        return False
    close = _reply_end(text, answer)
    if close is None:
        return False
    reply = " ".join(text[answer.end():close].split())
    if _has_interaction(reply):
        return False
    for cue in _REPLY_TURN.finditer(reply):
        if not cue["count"]:
            return False
        if _ROTATION_ACT.search(reply, 0, cue.start()):
            continue
        if _RECIPIENT.search(reply, 0, cue.start()) and _ROTATING_OBJECT.match(reply[cue.end():]):
            continue
        if not (_ROTATION_STEP.search(reply, 0, cue.start()) and _ROTATION_UNIT.match(reply[cue.end():])):
            return False
    return True


def _physical_context(before: str, after: str, *, follows_move: bool = False) -> bool:
    """Exclude explicit controls or a move governing an otherwise physical phrase."""
    left, right = _sentence_sides(before, after)
    for side in (left, right):
        if _has_interaction(side):
            return False
    if follows_move:
        # An ordinal can be the move just made: "He rolled the dice. The
        # lock clicked on the second turn." Stop at the preceding sentence.
        sentences = re.split(r"[.!?\n]+\s*", _join_titles(before))
        previous = sentences[-2] if len(sentences) > 1 else ""
        if _GAME_ACTION.search(previous) or _TABLETOP_ACTION.search(previous):
            return False
    return True


def _virtual_action(before: str, after: str) -> bool:
    return any(_VIRTUAL_SCENE.search(side) for side in _sentence_sides(before, after))


def _instrument_context(before: str, after: str) -> bool:
    return _physical_context(before, after) and not any(
        _LEVEL_INTERFACE.search(side) for side in _sentence_sides(before, after)
    )


def _previous_placement(text: str, start: int, *, ownership: bool) -> bool:
    """Resolve a tool from its latest placement, never from a menu or label."""
    recent = text[max(0, start - 1536):start]
    for cue in reversed(list(_LEVEL_INTERFACE.finditer(recent))):
        if cue[0].lower() != "level":
            return False
        left = recent[max(0, cue.start() - 256):cue.start()]
        right = recent[cue.end():cue.end() + 96]
        if _enclosing_command(left, "level") or _LEVEL_PROGRESS.search(left):
            return False
        if ownership:
            # Ownership answers the immediately preceding storage question.
            place = _LEFT_TOOL.search(left)
            loc = _STORAGE_LOCATION.match(right)
            if not loc or not _OWNERSHIP_REPLY.match(right[loc.end():]):
                return False
        elif _TOOL_PURPOSE.match(right) and (bring := _BRING_TOOL.search(left)):
            if _is_ui_command(left, bring.start(), allow_modifiers=True):
                return False
            continue
        else:
            place = _PLACE_TOOL.search(left) if _WORK_SURFACE.match(right) else None
        return bool(
            place and _instrument_context(left, right)
            and not _is_ui_command(left, place.start(), allow_modifiers=True)
        )
    return False


def _tool_reference(text: str, start: int, before: str, after: str) -> Optional[re.Match[str]]:
    """Resolve the word from the bubble, physical storage or a prior placement."""
    # A definition names the same object twice. Other occurrences still
    # go through the control and progress checks individually.
    if _TOOL_DEFINITION.match(after) and _physical_context(before, after):
        return _LEVEL_DESCRIPTION.search(before)
    if _NEXT_BUBBLE.match(after) and _instrument_context(before, after.split(".", 1)[1]):
        return _INSPECT_TOOL.search(before)
    if handling := _tool_handling(before, after):
        if _recent_instrument(text, start, after, indirect=True):
            return handling
    if not _instrument_context(before, after):
        return None
    if (storey := _BUILDING_STOREY.search(before)) and not _virtual_action(before, after):
        return storey
    if _AGAINST_IT.match(after) and _WORKPIECE.search(_sentence_sides(before, after)[0]):
        return _PLACE_TOOL.search(before)
    if (fetch := _FETCH_TOOL.search(before)) and (placement := _FETCHED_PLACEMENT.match(after)):
        if _WORK_SURFACE.match(after[placement.end():]):
            return fetch
    if _SLIDE_DISTANCE.match(after):
        if _virtual_action(before, after):
            return None
        if slide := _POSITION_TOOL.search(before):
            return slide
    if moving := _BUBBLE_IN_MOTION.search(before):
        if not _virtual_action(before, after):
            return moving
    if _BUBBLE_MOVED.match(after) and (bubble := _BUBBLE_OF.search(before)):
        return bubble
    if _TOOL_BUBBLE.match(after) and not _virtual_action(before, after):
        return _LEVEL_DESCRIPTION.search(before)
    if _IN_HAND.match(after):
        return _CARRY_BY_HAND.search(before) or _INSPECT_TOOL.search(before) or _SECOND_LOOK.search(before)
    if _UNDER_ARM.match(after):
        return _TUCKED_TOOL.search(before)
    if _READING_AFTER_PLACEMENT.match(after):
        return _PLACE_TOOL.search(before)
    if re.match(_OBJECT_BOUNDARY, after) and (raised := _RAISED_TOOL.search(before)):
        return raised
    if packed := _CARRIED_WITH_TOOLS.search(before):
        return packed
    if _WORK_SURFACE.match(_SLIDE_DIRECTION.sub("", after)) and (placed := _POSITION_TOOL.search(before)):
        return placed
    if _WORK_SURFACE.match(after):
        return _LEFT_TOOL.search(before) or _INSPECT_TOOL.search(before)
    if _STORAGE_LOCATION.match(after):
        return _LEFT_TOOL.search(before)
    if _LAID_DOWN.match(after):
        return _POSITION_TOOL.search(before)
    if _MOVING_BUBBLE.search(_sentence_sides("", after)[1]):
        if _RESTING_TOOL.match(after):
            return _MATERIAL_LEVEL.search(before)
        return _POSITION_TOOL.search(before) or _PLACE_TOOL.search(before) or _INSPECT_TOOL.search(before)
    if _TOOL_ROTATION.match(after) and _previous_placement(text, start, ownership=False):
        return _HANDLE_INSTRUMENT.search(before)
    # Delivering, returning or looking at an unnamed level requires a
    # preceding instrument. A physical action alone is ambiguous here.
    reference = None
    if _SETTLED_TOOL.match(after):
        reference = _LEVEL_DESCRIPTION.search(before)
    elif _DUE_BACK.match(after):
        reference = _BORROWER.search(before)
    elif _HANDLED.match(after):
        reference = _RETURN_TO_TOOL.search(before)
        if not reference and re.match(_OBJECT_BOUNDARY, after):
            reference = _DELIVER_TOOL.search(before)
    if reference and _recent_instrument(text, start, after, indirect=True):
        return reference
    if _TOOL_ORIGIN.match(after) and _previous_placement(text, start, ownership=True):
        return _LEVEL_DESCRIPTION.search(before)
    if _TOOL_PURPOSE.match(after) and (carried := _BRING_TOOL.search(before)):
        if _previous_placement(text, start, ownership=False):
            return carried
    return None


def _rescuing_structure(context: str) -> bool:
    objects = list(_OBJECT_START.finditer(context))
    if not objects:
        return False
    last = objects[-1].start()
    reference = _ENDANGERED.match(context, last)
    return bool(
        reference and not _STORAGE.search(context, reference.end())
        and not _OPENED_OBJECT.search(context, reference.end())
    )


def _physical_antecedent(
    text: str, start: int, after: str, *, cue: re.Pattern[str] = _STEPS, direct: bool = False,
) -> bool:
    """Follow the latest physical cue, including the sentence that supplied it."""
    chess = cue is _CHESS_TABLE
    railing = cue is _ROUTE
    recent, offset = _source_window(text, start, 1536 if chess else 512)
    right = _sentence_sides("", after)[1]
    if direct and not _STEPS.search(right):
        cue = _ROAD
    references = list(cue.finditer(recent, offset))
    if not references and not direct:
        return False
    # Repeating the location after the action does not reset its context.
    # A road and a stairwell, however, need not refer to the same place.
    anchor = references[-1].start() if references else len(recent)
    # "A chessboard appeared on screen. They finished their game."
    # A new physical scene can reset earlier display or game evidence.
    begin = max(recent.rfind(mark, 0, anchor) for mark in ".!?") + 1
    if direct:
        # A stated return to real life, or a distinct route outdoors,
        # supplies a new scene. Keep any evidence in that sentence.
        current = max(recent.rfind(mark) for mark in ".!?") + 1
        left = recent[current:]
        if _REAL_WORLD.match(left) or (_OUTSIDE.match(left) and _NEW_ROUTE.search(right)):
            begin = current
    context = recent[begin:] + " " + right
    if _VIRTUAL_SCENE.search(context):
        return False
    if chess:
        return True
    if _has_interaction(context):
        return False
    if railing:
        return not _ROUTE_PLAY.search(context)
    return not (_TABLETOP.search(context) or _HANDOFF_GAME.search(context))


def _earlier_motion(
    text: str, start: int, before: str, after: str, position: Optional[re.Match[str]],
) -> bool:
    """Connect a definite reference to a recent action or the same named bend."""
    recent = text[max(0, start - 768):start]
    left, right = _sentence_sides(before, after)
    # "Move" can be a physical verb in earlier paragraphs. Keep weak
    # signals local to this sentence, and require stronger evidence elsewhere.
    if _HANDOFF_GAME.search(left) or _HANDOFF_GAME.search(right):
        return False
    if any(pattern.search(recent) or pattern.search(right) for pattern in (_TABLETOP, _GAME_ACTION)):
        return False
    if motion := _APPROACH_TURN.search(before):
        if _is_ui_command(before, motion.start()):
            return False
        if _ROUTE_MOTION.search(recent[-256:]) or _HAND_ON_MECHANISM.search(recent):
            return True
    if position and _POSITION_INTRO.search(before[:position.start()]):
        # A repeated ordinal alone is ambiguous. Its previous use must
        # actually describe a route in the same sentence.
        for match in reversed(list(_NAMED_TURN.finditer(recent))):
            if match["place"].lower() == position["place"].lower():
                return bool(_ROUTE.search(_sentence_sides(recent[:match.start()], "")[0]))
    return False


def is_ordinary_english_use(text: str, occurrence: re.Match[str]) -> bool:
    """Check one word in a bounded window, giving explicit UI commands priority."""
    word = occurrence.group(1).lower()
    start, end = occurrence.span(1)
    # Keep route, game and other word-sense evidence local. Only
    # command checks need a longer prefix to reconstruct the speaker.
    context = text[max(0, start - 256):start]
    before, after = context[-96:], text[end:end + 96]
    offset = len(context) - len(before)

    def command_at(local_end: Optional[int] = None, *, allow_modifiers: bool = False) -> bool:
        limit = None if local_end is None else offset + local_end
        return _is_ui_command(context, limit, allow_modifiers=allow_modifiers)

    allow_modifiers = word in {"system", "load", "level", "game", "player", "quest"}
    if command_at(allow_modifiers=allow_modifiers):
        return False
    # In "Click Turn it a quarter turn", only the first verb is the command.
    lead = re.split(r"\bturn\b", context, flags=re.I)[-1] if word == "turn" else context
    if _enclosing_command(lead, word, titled=occurrence[1][0].isupper()):
        return False
    if word == "turn" and (age := _AGE.match(after)) and (subject := _AGE_CONTEXT.search(before)):
        tail = after[age.end():]
        if _BIRTHDAY_DATE.match(tail) or (subject["coming"] and re.match(_OBJECT_BOUNDARY, tail)):
            return not command_at(subject.start()) and not _game_action_in_sentence(before, after)
    turn_quantity = _TURN_QUANTITY.match(after) if word == "turn" else None
    if _LABEL.match(after) and not (_QUANTITY.match(after) or turn_quantity):
        return False

    if word == "save" and _SPARED.match(after):
        return not _game_action_in_sentence(before, after)
    if word == "save" and _PRESERVED_OBJECT.match(after) and (effort := _RESCUE_ATTEMPT.search(before)):
        return bool(
            _rescuing_structure(context)
            and not command_at(effort.start()) and not _game_action_in_sentence(before, after)
        )
    if word == "save" and _RESCUE.match(after):
        return True
    if word == "save" and _PRESERVED_OBJECT.match(after) and (cost := _PRESERVATION_COST.search(before)):
        return not (command_at(cost.start()) or _game_action_in_sentence(before, after))
    if word == "save" and re.match(_OBJECT_BOUNDARY, after):
        if obj := _FRONTED_STRUCTURE.search(before):
            return not command_at(obj.start())
        if rescue := _RESCUE_PURPOSE.search(before):
            return not command_at(rescue.start()) and _physical_context(before, after)
    if word == "level":
        if _LEVEL_UP_CONTROL.match(after):
            return False
        if (label := _LEVEL_LABEL.search(before)) and command_at(label.start(), allow_modifiers=True):
            return False
        tool = _LEVEL_TOOL.search(before) or _HELD_LEVEL.search(before)
        if not tool and (bubble := _LEVEL_BUBBLE.search(before)):
            if _bubble_game(before, after):
                return False
            tool = bubble
        if not tool:
            tool = _TOOL_SURFACE.search(before)
        if not tool and _BUBBLE_DESCRIPTION.match(after) and not _bubble_game(before, after):
            tool = _LEVEL_DESCRIPTION.search(before)
        if not tool:
            tool = _tool_reference(text, start, before, after)
        if not tool and _TOOL_LIST.match(after):
            tool = _CARRIED_LEVEL.search(before)
        if not tool and _SUPPLIES.match(after):
            tool = _MATERIAL_LEVEL.search(before)
        if not tool and _WORK_SURFACE.match(after):
            tool = _PLACE_TOOL.search(before)
        if not tool and not _bubble_game(before, after):
            handled = _HANDLED.match(after) or _TOOL_ROTATION.match(after)
            handle = _HANDLE_INSTRUMENT.search(before) if handled else None
            if not handle and _READING.match(after):
                handle = _LEVEL_DESCRIPTION.search(before)
            if handle and _recent_instrument(text, start, after):
                tool = handle
        if tool:
            return not (command_at(tool.start(), allow_modifiers=True) or _LEVEL_PROGRESS.search(before))
        if _LEVEL_ACTION.match(after):
            # Match the whole hyphenated verb when looking for a button caption.
            verb_prefix = re.sub(r"\bre-$", "", before, flags=re.I)
            action = _DIRECTED_VERB.search(verb_prefix)
            if action or _INSTRUCTION_START.search(verb_prefix):
                return not (
                    command_at(action.start() if action else None) or _game_action_in_sentence(before, after)
                )
    if word == "game":
        match_end = _CHESS_RESIGNATION.search(before)
        if not match_end and (finished := _MATCH_END.search(before)):
            if _physical_antecedent(text, start, after, cue=_CHESS_TABLE):
                match_end = finished
        if match_end:
            return not command_at(match_end.start()) and _physical_context(before, after)
    if word == "load":
        if _LOAD_COMPOUND.match(after):
            return True
        if _LOADED_PART.match(after) and (change := _STRUCTURAL_LOAD.search(before)):
            return not command_at(change.start()) and _physical_context(before, after)
    if word == "turn":
        if _TURN_END.match(after) or _MATCH_INTERVAL.match(after):
            return False
        # "Turn two:" is a label, but a written quantity can modify the
        # following noun ("turn one of the keys", "turn three times").
        number = _TURN_NUMBER.match(after)
        if number and (
            re.search(r"\bin $", before, re.I)
            or re.match(r"""^\s*(?:$|[.:;!?"'”’])""", after[number.end():])
            or (not turn_quantity and _game_action_in_sentence(before, after))
        ):
            return False
        if change := _CONVERSION.match(after):
            if (
                _converts_resource(change) or _game_action_in_sentence(before, after)
                or any(_REWARD.search(side) for side in _sentence_sides(before, after))
            ):
                return False
            if verb := _DIRECTED_VERB.search(before):
                # "Musical score" is not a scoreboard. Keep all controls
                # outside the identified noun phrases visible to the check.
                context_after = _ORDINARY_RESOURCE.sub(" ", change[0]) + after[change.end():]
                return (
                    not command_at(verb.start()) and not _CLICK_TO.search(before)
                    and not _virtual_action(before, after) and _physical_context(before, context_after)
                )
        if turn_quantity and turn_quantity.group("part") and _INSTRUCTION_START.search(before):
            return not _game_action_in_sentence(before, after)
        # "They pass the next turn in the road" describes the same motion
        # as "they passed it". Check the whole reference before the shorter
        # imperative pattern can split off a possessive or a modifier.
        route = _ROUTE_COMPLEMENT.match(after)
        # A line wrap inside "in the road" must not hide a later game
        # action. Keep every other line boundary, including those in UI text.
        if route and "\n" in route[0]:
            after = route[0].replace("\n", " ") + after[route.end():]
        cost = _SPENT_TURN.search(before)
        if cost and _LOCK_POSITION.match(after) and not cost["wait"]:
            # A measured rotation is not a portion of a move. Keep the
            # whole verb phrase so a button caption remains a command.
            return bool(
                cost["use"] and _LOCK_ANGLE.search(before)
                and not command_at(cost.start()) and not _virtual_action(before, after)
                and _physical_context(before, after)
            )
        if cost and cost["passing"] and (
            route or _NAVIGATION.match(after)
            or (_ROUTE_POSITION.search(before) and (_ROUTE.search(before) or _ROUTE.search(after)))
        ):
            return not (_has_turn_cost_or_command(before, after, cost) or _GAME_TURN_QUALIFIER.search(cost[0]))
        if command := _TURN_COMMAND.search(before):
            # "Finish the turn to starboard" describes a maneuver. A quoted
            # button label or an accompanying game action still takes priority.
            return bool(
                command.group("maneuver")
                and _NAVIGATION.match(after)
                and not command_at(command.start())
                and not _game_action_in_sentence(before, after)
            )
        # Resolve independently identified movement before inspecting
        # a following clause ("with a quarter-turn it left its socket").
        if fraction := _FRACTION.search(before):
            return not command_at(fraction.start())
        if _INSTRUCTION_START.search(before) and _physical_reply(text, start, end):
            return True
        # An explicit unit identifies the rotation even just after a
        # tabletop move. Only consult the prior sentence for a bare ordinal.
        allocation = _TURN_ALLOCATION.search(before)
        if _ROTATING_OBJECT.match(after) and (reference := allocation or _BEND_REFERENCE.search(before)):
            return not (
                cost or _GAME_TURN_QUALIFIER.search(reference[0]) or command_at(reference.start())
                or not _physical_context(before, after)
            )
        if not cost and not _game_action_in_sentence(before, after):
            if movement := _MECHANICAL_TWIST.search(before):
                return not command_at(movement.start()) and _physical_context(before, after)
            if twist := _MEASURED_TWIST.search(before):
                return (
                    not command_at(twist.start()) and _physical_context(before, after)
                    and not _virtual_action(before, after)
                    and not _AWARD_RECIPIENT.match(after) and not _EXTRA_PLAY.match(after)
                )
            if _KEY_IN_LOCK.match(after):
                # “On your turn it ...” begins another clause. A key in a
                # lock needs an action, not just the pronoun and location.
                verb = _DIRECTED_VERB.search(before) or _ACTION_OPERATOR.search(before)
                return bool(
                    (verb or _INSTRUCTION_START.search(before))
                    and not command_at(verb.start() if verb else None)
                    and not _CLICK_TO.search(before)
                    and not _virtual_action(before, after)
                    and _physical_context(before, after)
                )
            if unlock := _LOCK_OPENED.search(before):
                return not command_at(unlock.start()) and _physical_context(before, after, follows_move=True)
            if _DESTINATION.match(after) and (bend := _ROUTE_POSITION.search(before)):
                return (
                    not command_at(bend.start()) and not _tabletop_turn(before, after, bend)
                    and _physical_context(before, after, follows_move=True)
                )
            motion = None
            if _PHYSICAL_CHANGE.match(after):
                motion = _DIRECTED_VERB.search(before)
            elif _ROTATION_PREDICATE.match(after) or re.match(_OBJECT_BOUNDARY, after):
                motion = _DRIVEN_PART.search(before) or _CONTROLLED_MOTION.search(before)
            if motion:
                return not command_at(motion.start()) and _physical_context(before, after)
            if _CHANGE_OF_COLOUR.match(after) and _physical_context(before, after):
                motion = _LIT_OBJECT.search(before)
            elif _ROTATE_IT.match(after):
                motion = _INTENDED_MOTION.search(before)
            elif _STEER.match(after):
                motion = _ACTION_OPERATOR.search(before) or _DIRECTED_VERB.search(before)
            elif re.match(_OBJECT_BOUNDARY, after) or _TOWARD.match(after):
                motion = _OBSERVED_ROTATION.search(before) or _TRIGGERED_MOTION.search(before)
            if motion:
                return not command_at(motion.start())
            if pause := _PAUSE_ON_ROUTE.search(before):
                left, right = _sentence_sides(before, after)
                if _ROUTE_MOTION.search(left):
                    return (
                        not command_at(pause.start()) and not _TABLETOP_ACTION.search(right)
                        and _physical_antecedent(text, start, after)
                    )
            if climb := _ON_ROUTE.search(before):
                left, right = _sentence_sides(before, after)
                if _ROUTE.search(left) or _ROUTE.search(right):
                    return not command_at(climb.start())
        expression = _TURN_EXPRESSION.search(before)
        if not expression and (after.startswith("?") or _ROTATION_PREDICATE.match(after)):
            if rotation := _ROTATION_QUESTION.search(before):
                return not command_at(rotation.start()) and _physical_context(before, after)
        if expression or _TURN_IDIOM.match(after):
            return _ordinary_turn_expression(before, after, expression, cost)
        if twist := _TWIST.search(before):
            return not command_at(twist.start()) and _physical_context(before, after)
        if motion := _ROUNDING_BEND.search(before):
            return not command_at(motion.start()) and not _game_action_in_sentence(before, after)
        if subject := _DESIGNED_TO_TURN.search(before):
            return not command_at(subject.start()) and not _game_action_in_sentence(before, after)
        # Only infer a switching action after establishing whether an
        # explicit rotation is located on the device ("give the dial
        # one turn on the radio").
        if switch := _SWITCH.match(after):
            if switch["back"] and (
                _CLICK_TO.search(before) or _virtual_action(before, after) or not _physical_context(before, after)
            ):
                return False
            # In "on your turn the lights on the board flash", the lights
            # start a new clause. A verb cue can independently license
            # "her" as an object ("saw her turn the lights on").
            verb = _ACTION_OPERATOR.search(before) or _SWITCH_REQUEST.search(before) or _DIRECTED_VERB.search(before)
            if not verb and not cost:
                verb = _SWITCH_SUBJECT.search(before)
            if not verb and not _INSTRUCTION_START.search(before):
                noun = _BEND_REFERENCE.search(before)
                if (
                    cost or _TURN_NOUN_END.search(before)
                    or (_TURN_FREQUENCY.search(before) and not _FREQUENCY_OPERATOR.search(before))
                    or (noun and _TURN_INTERVAL.search(before[:noun.start()]))
                ):
                    return False
            return not _switch_in_game_action(before, after)
        if _POWER_STATE.match(after) and _AUTOMATIC_DEVICE.search(before):
            return not (cost or _switch_in_game_action(before, after))
        counted = _COUNTED_ROTATION.match(after)
        if _BY_HAND.match(after) or counted:
            verb = _DIRECTED_VERB.search(before) or _MANUAL_SUBJECT.search(before)
            if verb or _INSTRUCTION_START.search(before):
                if command_at(verb.start() if verb else None):
                    return False
                return _physical_context(before, after) if counted else not _game_action_in_sentence(before, after)
        if directed := _DIRECTED_OBJECT.match(after):
            return _directed_turn(before, after, directed)
        if route and cost:
            purpose = after[route.end():]
            if _has_turn_cost_or_command(before, after, cost):
                return False
            if cost["wait"]:
                return bool(_BEND_VISIBILITY.match(purpose) and not _GAME_TURN_QUALIFIER.search(cost[0]))
            return bool(
                cost["use"] and (_BEND_PURPOSE.match(purpose) or (route["road"] and _PASS_VEHICLE.match(purpose)))
            )
        if route and (verb := _LEFT[word].search(before)):
            # In "watched her turn in the road", her is the object of watched.
            return not command_at(verb.start()) and not _game_action_in_sentence(before, after)
        if (more := _MORE_TURN.search(before)) and (tag := _DIALOGUE_TAG.match(after)):
            context = re.split(r"[.!?\n]", before[:more.start()].rstrip(" \t\r\n.!?"))[-1]
            speech = re.split(r"[.!?\n]", after, maxsplit=1)[0]
            return bool(
                after[1] == _DIALOGUE_QUOTES[more[1]]
                and (_STEPS.search(context) or _AT_STAIRS.match(after[tag.end():]))
                and not any(p.search(context) or p.search(speech) for p in (_HANDOFF_GAME, _TABLETOP))
                and not _game_action_in_sentence(before, after)
            )
        if handoff := _HANDOFF.search(before):
            if _game_action_in_sentence(before, after):
                return False
            # Quotation marks alone neither permit nor reject a turn.
            # "Your turn to speak" has its own independent complement.
            if reason := _HANDOFF_REASON.match(text[end:end + 192]):
                opening = handoff[1]
                closing = _DIALOGUE_QUOTES[opening]
                if reason["close"] and (reason["close"] != closing or reason["reopen"] != opening):
                    return False
                rest = text[end + reason.end():end + reason.end() + 96]
                following = _sentence_sides("", rest.lstrip())[1]
                return bool(
                    reason[0][-1] == closing
                    and not _HANDOFF_GAME.search(reason[0])
                    and not _TABLETOP.search(reason[0])
                    and not _PLAY_OR_DISPLAY.search(_RELATIVE_ROTATION.sub("", reason[0]))
                    and not _GAME_ACTION.search(following) and not _TABLETOP_ACTION.search(following)
                )
        if not cost and (climb := _ASCENDING.match(after)) and (count := _COUNT_BENDS.search(before)):
            return not command_at(count.start()) and _physical_antecedent(
                text, start, after, direct=bool(climb["route"])
            )
        if not cost and _LIMITED_SIGHT.match(after) and (bend := _ORDINAL_BEND.search(before)):
            _, right = _sentence_sides(before, after)
            return not command_at(bend.start()) and _physical_antecedent(
                text, start, after, direct=bool(_ROUTE.search(right))
            )
        position = _ROUTE_POSITION.search(before)
        motion = _APPROACH_TURN.search(before)
        if position:
            # Check the entire label before either a nearby staircase or a
            # more distant mention can establish a physical interpretation.
            intro = motion or _POSITION_INTRO.search(before[:position.start()]) or position
            if command_at(intro.start()) or _TURN_COMMAND.search(before[:position.start()]):
                return False
            if not route and _tabletop_turn(before, after, position):
                return False
        if (rail := _RAIL_POSITION.search(before)) and _ROUTE_RAIL.match(after):
            # Consult the source of the route even when it is also
            # close enough to satisfy the generic route check below.
            _, right = _sentence_sides(before, after)
            return not cost and not command_at(rail.start()) and _physical_antecedent(
                text, start, after, cue=_ROUTE, direct=bool(_ROUTE.search(right))
            )
        if not cost and (position or motion) and _earlier_motion(text, start, before, after, position):
            return True
        if position:
            # The route might be in adjacent dialogue, but a game action in
            # the same sentence wins even if the previous sentence named stairs.
            return bool(
                (_ROUTE.search(before) or _ROUTE.search(after))
                and not cost
                and not _game_action_in_sentence(before, after)
            )
        if route:
            # "Of the staircase" already identifies a route. An optional
            # determiner only helps find the start of an unquoted UI label.
            if _game_action_in_sentence(before, after):
                return False
            if owner := _POSSESSIVE_TURN.search(before):
                lead = before[:owner.start()]
                motion = _APPROACH_BEND.search(lead)
                if not motion and route.group("road"):
                    motion = _ROAD_MANEUVER.search(lead)
                return bool(motion and not command_at(motion.start()))
            bend = _BEND_REFERENCE.search(before)
            return not (bend and command_at(bend.start()))
        # Resolve the physical unit, idiom or route before treating a
        # bare grant of a move as gameplay. A direction by itself is not
        # a unit in "give him one turn clockwise on the board".
        if allocation:
            return bool(
                _AT_WHEEL.match(after) and not command_at(allocation.start())
                and not _game_action_in_sentence(before, after)
            )
    if word == "option":
        prefix = None
        if re.match(r" (?:but|except) to\b", after, re.I):
            prefix = _NO_OPTION.search(before)
        elif re.match(r" (?:was|is) to\b", after, re.I):
            prefix = _ONLY_OPTION.search(before)
        return bool(prefix and not command_at(prefix.start()))
    if word in _LEFT and (phrase := _LEFT[word].search(before)):
        if word == "turn" and any(_REWARD.search(side) for side in _sentence_sides(before, after)):
            return False
        return not command_at(phrase.start(), allow_modifiers=allow_modifiers)
    if word in _RIGHT and _RIGHT[word].match(after):
        return True
    # Inference is a last resort. A direction, object or idiom can
    # establish the sense without a staircase or a physical mechanism.
    if word == "turn" and not _SPENT_TURN.search(before):
        perception = None
        if _INSIDE.match(after):
            perception = _HEARD_MOVEMENT.search(before)
        elif _CHANGE_RESULT.match(after):
            perception = _PERCEIVED_CHANGE.search(before)
        if perception:
            return (
                not command_at(perception.start()) and not _virtual_action(before, after)
                and _physical_context(before, after)
            )
        if (one := _ONE_BEND.search(before)) and (resume := _RESUME_CLIMB.match(after)):
            return (
                _DIALOGUE_QUOTES[one[1]] == resume[1] and not command_at(one.start())
                and _physical_antecedent(text, start, after)
            )
        if movement := _RESTORE_MOTION.search(before):
            return (
                not command_at(movement.start()) and _physical_context(before, after, follows_move=True)
                and _physical_antecedent(text, start, after, cue=_ROTATING_MACHINE)
            )
        if sequence := _SUCCESSIVE_BENDS.search(before):
            return not command_at(sequence.start()) and _physical_antecedent(text, start, after)
    return False
