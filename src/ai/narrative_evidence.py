"""Only positive evidence of a game operation can block a story.

The absence of a known literary usage is never evidence. Keep the target of
one operation local, so that a normal occurrence cannot hide a second one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.ai.text_quality import STATE_RECORD

SIGNAL_WORDS_ZH = [
    "游戏",
    "模拟",
    "系统",
    "属性值",
    "精力值",
    "情绪值",
    "玩家",
    "NPC",
    "任务",
    "等级",
    "经验值",
    "技能点",
    "存档",
    "读档",
    "重启",
    "回合",
    "选项",
    "剧情线",
]

SIGNAL_WORDS_EN = [
    "game",
    "simulation",
    "system",
    "stats",
    "energy points",
    "mood value",
    "player",
    "NPC",
    "quest",
    "level",
    "XP",
    "save",
    "load",
    "restart",
    "turn",
    "option",
    "storyline",
]

# Require an interface gesture with a target or an explicit game operation.
# A device, game, player, score or direction by itself is not an instruction.
# Quoted labels and capitalized action captions carry evidence that a
# following word belongs to a control. A generic gesture by itself does not.
_CAPTION = re.compile(
    r"""(?:^|[.!?:;…\n“”"‘’']\s*|\b(?:please|then|now|next)\s+)"""
    r"""(?:click|tap)\s+(?=(?-i:[A-Z])|to\s)(?:(?!\s+(?:to|and|while)\s)[^.!?;…,"”’'\n]){0,72}$""",
    re.I,
)
_LABEL = re.compile(
    r"""\b(?:buttons?|icons?|menu items?|links?|tabs?|commands?|options?|controls?|prompts?|labels?)\s+"""
    r"""(?:named|marked|labeled|labelled|called|reading|saying|that (?:says?|reads?)|with the (?:text|label))"""
    r""":?\s+["‘“']?(?:[^"”’.!?;\n]|(?<=\w)’(?=\w)){0,72}$"""
    r"""|\b(?:click(?:ed)?|tap(?:ped|ping)?|press(?:ed)?|select(?:ed|ing)?|choose|push|hit|touch|activate)"""
    r"""\s+(?:on\s+)?(?:the\s+)?(?:(?:next|first),?\s+)?["“‘'][^“”".!?;]{0,72}$""", re.I,
)
_TARGET = re.compile(
    r"\b(?:click|tap|press|select|choose|activate|hit|push|touch|clicked|pressed|tapped|selected)\s+"
    r"(?:on\s+)?(?:(?:the|a|next|your|new|end|last|saved)\s+){0,3}$", re.I,
)
_INTERFACE = re.compile(
    r"""['"”’]?(?:[-‑ ]up)?\s+(?:buttons?|icons?|menus?|slots?|selector|prompts?|"""
    r"settings|controls?|panel|hotkey|shortcut)\b", re.I,
)
_COMMAND = re.compile(
    r"""(?:^|[.!?;:…\n“”"‘’']\s*|\b(?:please|then|now|next)\s+)"""
    r"(?:(?:press|click|tap)\s+(?:next|continue)\s+to\s+)?"
    r"(?:end|begin|start|skip|pass|lose|spend|use|forfeit|pause|open|check|unlock|replay|complete|beat|"
    r"advance to|go back to|jump to|go to|return to|switch to|view|resume|quit|exit|upgrade|restart|load|save)\s+"
    r"(?:the rest of )?(?:(?:an?|the|this|your|another|extra|bonus|next|current|previous|new|remaining|last|first)\s+){0,3}$",
    re.I,
)
_NUMBER = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
_END_TARGET = re.compile(
    rf"""^\s*(?:#?{_NUMBER}|now)?\s*(?:$|[,.!?;:“”"'‘’])""",
    re.I,
)
_FILE_TARGET = re.compile(
    r"\s+(?:(?:a|the|your|this|saved|last|next|new)\s+){0,3}(?:game|slot|progress|checkpoint|session|level|save|file)\b",
    re.I,
)
_SHORTCUT = re.compile(
    r"\s+(?:it\s+)?(?:and quit|to (?:disk|(?:(?:a|the|new|next|saved) ){0,2}slot)|as (?:a checkpoint|a file)|from the menu|with a click|with the \w+ button|"
    r"(?:using|with)\s+(?:(?:the|a|your)\s+)?(?:F\d{1,2}|Ctrl[+-]\w|Cmd[+-]\w|hotkey|keyboard shortcut|mouse))\b",
    re.I,
)


def _explicit_control(text: str, occurrence: re.Match[str]) -> bool:
    start, end = occurrence.span(1)
    word = occurrence[1].casefold()
    left = text[max(0, start - 128):start]
    right = text[end:end + 96]
    if _LABEL.search(left):
        return True
    if _CAPTION.search(left) or (text[start].isupper() and re.search(r"\b(?:[Cc]lick|[Tt]ap)\s+$", left)):
        return True
    if word in {"level", "turn", "game", "save", "load", "restart", "quest", "stats", "xp"} and _INTERFACE.match(right):
        return True
    if word == "system" and re.search(r"\bopen (?:the )?$", left, re.I) and _INTERFACE.match(right):
        return True
    if word == "option" and re.search(r"\b(?:choose|select) (?:the )?(?:first|second|third|last) $", left, re.I):
        return True
    if _TARGET.search(left) and (
        _END_TARGET.match(right)
        or re.match(r"\s+(?:for|to)\b", right, re.I)
        or (word == "option" and re.match(r"\s+[A-Z]\b", right))
        or (word == "level" and re.match(r"\s+up\b", right, re.I))
    ):
        return True
    if word == "turn" and re.search(r"\b(?:end|skip|forfeit) your\s+$", left, re.I):
        return True
    if word == "turn" and _COMMAND.search(left) and re.match(
        rf"\s+(?:to (?:look|play|collect|earn|see)|counter|timer|{_NUMBER} of {_NUMBER})\b", right, re.I
    ):
        return True
    if word == "xp" and re.search(r"\b(?:gain|spend)\s+$", left, re.I):
        return True
    if word in {"save", "load", "restart"} and (_FILE_TARGET.match(right) or _SHORTCUT.match(right)):
        return True
    if word == "load" and re.match(r"\s+(?:the )?(?:next|saved) (?:chapter|story)\b", right, re.I):
        return True
    if word == "save" and re.match(r"[^.!?;\n]{0,36}\bto slot \d+\b", right, re.I):
        return True
    if word == "game" and re.search(r"\bthis is a\s+$", left, re.I) and re.match(
        r"\s+where players\b", right, re.I
    ):
        return True
    return bool(
        word in {"game", "level", "turn", "quest", "xp", "stats", "energy points", "save"}
        and _COMMAND.search(left) and _END_TARGET.match(right)
    )


# Navigation controls can be complete instructions without a vocabulary hit.
_NAVIGATION = re.compile(
    r"""\b(?:press|click|tap|push)\s+(?:the\s+)?["'‘“]?(next|continue|end|back)["'’”]?"""
    r"""(?:\s+button)?(?=\s+(?:to (?:continue|end|resume|play|return)|on the screen)\b|[.!?]|$)""", re.I,
)

_WIDGET_ACTION = re.compile(
    r"""\b(?:click|tap|activate|select)\s+(?:on\s+)?(?:the\s+)?(?:linked\s+)?(button|icon|control)(?=[.!?\n]|$)"""
    r"""|\b(?:press|tap|click|push)\s+["'‘“](back|continue|next|end)["'’”]""", re.I,
)

# Match compound commands even when CJK does not provide whitespace.
_CHINESE_CONTROL = re.compile(
    r"(?:点击|点按|按下|选择|打开|读取|载入|切换|进入|退出|结束|开始|跳过|消耗|获得|解锁|提升|增加|扣除|重启)"
    r"[“「『\"【 \t]*(?:当前|本|下|上|这|一|个|新|该|你的|第|[0-9]){0,5}"
    r"(回合|存档|读档|技能点|经验值|选项|精力值|情绪值|属性值|系统菜单)"
    r"|(?:点击|点按|按下)[“「『\"【 \t]*(继续|下一步|下一回合|开始游戏|结束游戏|退出游戏)"
    r"|(?:^|[。！？：\n])\s*(?:请)?(?:开始|结束|退出|重启)(游戏)(?=[！。\n]|$)"
    r"|(?:获得|消耗|增加|扣除|奖励)(?:了)?\s*\d+\s*点?(经验值|技能点|精力值|情绪值|属性值)"
    r"|玩家[，,：:]\s*(?:请)?(存档|读档)"
    r"|(精力值|情绪值|经验值|技能点|属性值)\s*[:：+\-]\s*\d+"
)
_CHINESE_LABEL = re.compile(r'(?:点击|按下|点按|选择)[“「『"【]([^”」』"】。\n]{1,40})[”」』"】]')
_MODEL_IDENTITY = r"作为(?:一[个名])?\s*(?:AI|人工智能)(?:\s*(?:语言模型|助手|模型))?\s*[，,]\s*"
_AUTHOR_INTRUSION = re.compile(
    rf"{_MODEL_IDENTITY}(?=我|以下|下面|接下来|这是|根据|无法|不能)"
    r"|根据(?:你的|用户|玩家)(?:要求|指令|设定)[，,]我将"
    r"|在(?:这个|我们的)(?:游戏|模拟|系统)中[，,]你"
    r"|(?:我|让我)(?:来)?(?:为你|给你)生成(?:一个|这篇|这段)?(?:故事|剧情|小说)"
    r"|接下来我(?:会|将)(?:为你|给你)(?:写|生成|创作)"
    r"|\bas an? AI(?: language model)?[,，]", re.I,
)


# Only a complete, standalone introduction at the start may be dropped.
# Other self-references need a sentence edit and another check.
_MODEL_HEADER = re.compile(
    rf"^\s*{_MODEL_IDENTITY}(?:以下|下面)是(?:根据你的(?:要求|设定)生成的)?(?:故事|续篇|正文)[。:：]\s*",
    re.I,
)


def strip_delivery_artifacts(story: str) -> str:
    return _MODEL_HEADER.sub("", STATE_RECORD.sub("", story))


_TERMS_EN = re.compile(r"\b(" + "|".join(SIGNAL_WORDS_EN) + r")\b", re.I)
_TERMS_ZH = re.compile("|".join(SIGNAL_WORDS_ZH) + r"|这个故事|本故事|这段故事|接下来的故事|(?:为你|给你)(?:写|创作)(?:一个|这篇|这段)?(?:故事|剧情|小说)", re.I)


@dataclass(frozen=True)
class MetaEvidence:
    controls: list[tuple[int, int]]
    commentary: list[tuple[int, int]]
    advisories: list[tuple[int, int]]

    @property
    def ambiguous(self) -> bool:
        return bool(self.advisories)


def meta_evidence(text: str) -> MetaEvidence:
    """Every suspected word has a position and a separate disposition."""
    controls = {m.span(m.lastindex) for m in _CHINESE_CONTROL.finditer(text) if m.lastindex}
    controls.update(m.span() for m in STATE_RECORD.finditer(text))
    controls.update(m.span(1) for m in _NAVIGATION.finditer(text))
    controls.update(m.span(m.lastindex) for m in _WIDGET_ACTION.finditer(text) if m.lastindex)
    for label in _CHINESE_LABEL.finditer(text):
        controls.update(m.span() for m in _TERMS_ZH.finditer(text, *label.span(1)))
    advisories = []
    for token in _TERMS_EN.finditer(text):
        if _explicit_control(text, token):
            controls.add(token.span())
        else:
            advisories.append(token.span())
    for token in _TERMS_ZH.finditer(text):
        if token.span() not in controls and not token.group().isascii():
            advisories.append(token.span())
    commentary = [match.span() for match in _AUTHOR_INTRUSION.finditer(text)]
    return MetaEvidence(sorted(controls), commentary, advisories)
