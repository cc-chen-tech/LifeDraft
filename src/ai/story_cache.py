"""Deterministic interface checks for cached stories and model choices."""

import re

# Only capture a gesture, game-specific label or explicit control suffix.
# Choosing a bare label ("选择存档", "Select Load") may be a plot decision.
_ZH_START = r"(?:请)?(?:(点击|单击|点按|轻触|按下)|选择)\s*(?:(?:上|下)方的?)?"
_ZH_LABEL = r"(?:存档|读档|(保存游戏|加载存档|{end_turn}|下一回合|重新开始游戏))"
_ZH_GOAL = r"以?(?:继续(?:游戏)?|保存进度)"
_EN_START = r"(?:please\s+)?(?:(click|tap|press)|{selection})\s+"
_EN_LABEL = r"(?:((?:{turn})\s+turn)|(?:save|load|restart)(\s+game)?)"
_EN_GOAL = r"\s+to\s+continue"

# Cache checks search narrative clauses using their original, narrower labels.
_INTERFACE_INSTRUCTION = re.compile(
    r"""(?:^|[。！？.!?；;：:，,\n])\s*["'“‘「]?(?:"""
    + _ZH_START + r"""["'“‘「【]?""" + _ZH_LABEL.format(end_turn="结束回合")
    + rf"""["'”’」】]?(?:按钮)?(?:{_ZH_GOAL})?"""
    + "|" + _EN_START.format(selection="select") + r"""(?:the\s+)?["'“‘]?"""
    + _EN_LABEL.format(turn="end") + rf"""["'”’]?(?:\s+button)?(?:{_EN_GOAL})?"""
    + r""")(?=[ \t]*(?:$|[\r\n。！？.!?；;，,"'”’」]))""",
    re.IGNORECASE,
)


def _label(pattern: str) -> str:
    # Only the control label may be quoted. Do not strip quotation marks
    # around the command itself or accept half of a quoted passage.
    pairs = ('""', "''", "“”", "‘’", "「」", "『』", "【】", "《》")
    quoted = "|".join(rf"{pair[0]}\s*{pattern}\s*{pair[1]}" for pair in pairs)
    return f"(?:{pattern}|{quoted})"


_ZH_OPTION = re.compile(
    _ZH_START + _label(_ZH_LABEL.format(end_turn="结束(?:本)?回合"))
    + rf"((?:按钮|键|图标)?(?:[，,]?{_ZH_GOAL})?)"
)
_EN_OPTION = re.compile(
    _EN_START.format(selection="select|choose") + r"(?:on\s+)?(?:the\s+)?"
    + _label(_EN_LABEL.format(turn="end|next"))
    + rf"((?:\s+(?:button|icon))?(?:{_EN_GOAL}(?:\s+(?:the\s+game|playing))?)?)",
    re.IGNORECASE,
)


def contains_interface_instruction(story: str) -> bool:
    """Recognize explicit instructions addressed to the reader in either locale."""
    return _INTERFACE_INSTRUCTION.search(story) is not None


def is_interface_option(text: str) -> bool:
    """Only a whole imperative, never a quote, question or bare selection."""
    action = text.strip().rstrip("。！；.!;").rstrip()
    match = _EN_OPTION.fullmatch(action) or _ZH_OPTION.fullmatch("".join(action.split()))
    return bool(match and any(match.groups()))
