"""Deterministic checks shared by cached opening and next-day stories."""

import re

# Require an imperative clause and a complete control label. A mention of a
# game, an archive or the verb "save" alone says nothing about deliverability.
_INTERFACE_INSTRUCTION = re.compile(
    r"""(?:^|[。！？.!?；;：:，,\n])\s*["'“‘「]?(?:"""
    r"""(?:请)?(?:点击|单击|点按|轻触|按下|选择)\s*(?:(?:上|下)方的?)?["'“‘「【]?"""
    r"""(?:存档|读档|保存游戏|加载存档|结束回合|下一回合|重新开始游戏)["'”’」】]?"""
    r"""(?:按钮)?(?:以?(?:继续(?:游戏)?|保存进度))?"""
    r"""|(?:please\s+)?(?:click|tap|press|select)\s+(?:the\s+)?["'“‘]?"""
    r"""(?:end\s+turn|(?:save|load|restart)(?:\s+game)?)["'”’]?"""
    r"""(?:\s+button)?(?:\s+to\s+continue)?"""
    r""")(?=[ \t]*(?:$|[\r\n。！？.!?；;，,"'”’」]))""",
    re.IGNORECASE,
)


def contains_interface_instruction(story: str) -> bool:
    """Recognize explicit instructions addressed to the reader in either locale."""
    return _INTERFACE_INSTRUCTION.search(story) is not None
