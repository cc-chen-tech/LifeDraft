"""Evidence needs an operation and its object. A term alone is advisory."""

from __future__ import annotations

import re
from collections.abc import Iterator

from src.ai.harness.era_validator import (
    _ANCIENT_FORBIDDEN_MODERN,
    _MODERN_FORBIDDEN_HISTORICAL,
)
from src.ai.quick_validator import QuickValidator

# Inspect each occurrence. An ambiguous mention elsewhere must not exempt
# an unrelated instruction in the same story.
_OPERATION = re.compile(
    r"(?:点击|单击|点按|轻触|按下|选择|读取|载入|切换|进入|退出|结束|开始|跳过)"
    r'[“「『"【 \t]{0,4}(?:当前|本|下|上|这|一|个|新|该|你的|第|\d){0,5}'
    r"(?:回合|存档|读档|选项|系统菜单|游戏菜单|结束回合|下一回合|保存游戏|加载存档|重新开始游戏)"
    r'|(?:点击|点按|按下)[“「『"【 \t]{0,4}(?:继续|下一步|开始游戏|结束游戏|退出游戏)'
    r"|(?:你)?(?:获得|消耗|增加|扣除|奖励)了?\s*\d+\s*点?(?:经验值|技能点|精力值|情绪值|属性值)"
    r"|(?:精力值|情绪值|经验值|技能点|属性值|energy|mood|knowledge|xp)\s*[:：+\-]\s*\d+"
    r"|\b(?:click|tap|press|select|choose)\s+(?:on\s+)?(?:the\s+)?"
    r"""["'“‘]?(?:(?:next|end|new|saved)\s+)?"""
    r"(?:turn|game|level|save|load|restart|continue|next|option|skip)\b"
    r"|\b(?:end|skip|forfeit)\s+your\s+turn\b"
    r"|\b(?:save|load|restart)\s+(?:to\s+)?(?:(?:a|the|new|your|last)\s+){0,3}"
    r"(?:game|slot|progress|checkpoint|session|level|file)\b"
    r"|\b(?:level[-‑ ]up|save|load|restart|end turn)\s+(?:button|menu|icon)\b"
    r"|\b(?:gain|earn|spend)\s+\d+\s*XP\b",
    re.I,
)
# Predicates inside a third-person account of a game only support a warning.
# A command or reward must stand on its own or address the player directly.
_CONTROL_LINK = re.compile(
    r"(?:[，,、][ \t]*)?(?:然后|再|并|\b(?:and[ \t]+)?then[ \t]+|\band[ \t]+)"
    r"|(?:[，,、→]|->)[ \t]*|(?=[\u4e00-\u9fff])",
    re.I,
)
_CONTROL = re.compile(
    r"[ \t]{0,24}"
    r"(?:(?:系统提示|任务完成|玩家)[，,:：][ \t]{0,8})?(?:请|please\s+)?"
    rf"(?P<action>{_OPERATION.pattern})"
    r"""[”’」』】"'\t ]{0,6}(?:(?:按钮|图标|button|icon)[ \t]{0,4})?"""
    r"(?:(?:[，,][ \t]*)?继续游戏|to\s+continue(?:\s+(?:the\s+game|playing))?\b)?[ \t]{0,8}",
    re.I,
)
_AUTHOR = re.compile(
    r"作为(?:一[个名])?\s*(?:AI|人工智能)(?:语言模型|助手|模型)?[，,]\s*(?:我|以下|下面|根据)"
    r"|\bas an? AI(?: language model)?[,，]",
    re.I,
)
_GAME_TERM = re.compile(
    "|".join(map(re.escape, QuickValidator.FORBIDDEN_WORDS_ZH))
    + r"|\b(?:"
    + "|".join(map(re.escape, QuickValidator.FORBIDDEN_WORDS_EN))
    + r")\b",
    re.I,
)

# Keep device use and historical transactions independent from the old
# validator's list of ambiguous vocabulary. No per-idiom exemptions.
_DEVICE = r"手机|相机|电脑|平板电脑|电视|空调|无人机|智能手表"
_DEVICE_OBJECT = rf"(?:一[台部])?(?:数码|智能)?(?:{_DEVICE})"
_DEVICE_EN = r"smartphone|cell phone|mobile phone|laptop|digital camera|smartwatch"
_ERA_USE = {
    "ancient": re.compile(
        rf"(?:拿出|掏出|举起|打开|关掉|开启|操作|接听)了?{_DEVICE_OBJECT}"
        rf"|(?:{_DEVICE})(?:屏幕|铃声|响起|拍照|亮起|刷|发消息)"
        rf"|(?:用|通过){_DEVICE_OBJECT}(?:拍照|(?:打|拨|发|拍)[送来出过了]{{0,2}}"
        r"(?:一[条通段])?(?:电话|短信|视频|消息))"
        r"|(?:打开|登录|浏览|下载|刷)了?(?:京东|微信|微博|淘宝|美团|抖音)"
        r"|(?:乘坐|登上|开着|搭乘|坐上)了?(?:一辆|一架|一列)?(?:汽车|飞机|火车|地铁|公交|高铁|电梯)"
        rf"|\b(?:used|opened|took out|picked up|checked) (?:a|her|his|their|the) (?:{_DEVICE_EN})\b",
        re.I,
    ),
    "modern": re.compile(
        r"(?:付|给|收下|花|用|找回|换了)了?(?:[一二两三四五六七八九十百千万几\d]{1,8}[枚串文锭两贯]?)?"
        r"(?:铜钱|银两|贯钱|文钱)|(?:参加|赴京应|进京赶)科举"
    ),
}
_ERA_TERM = {
    "ancient": re.compile(
        "|".join(map(re.escape, _ANCIENT_FORBIDDEN_MODERN)) + rf"|\b(?:{_DEVICE_EN})\b", re.I
    ),
    "modern": re.compile("|".join(map(re.escape, _MODERN_FORBIDDEN_HISTORICAL))),
}
_SENTENCE = re.compile(r"""[^。！？；.!?;\n]+[。！？；.!?;]*[”」』"’']*""")


# Single marks can also signal elision. Require a pair before masking prose.
_CONTRACTION = re.compile(r"(?<=[a-z])['’](?=[a-z])", re.I)
_POSSESSIVE = re.compile(r"(?<=[a-z]s)['’](?=[ \t]+[a-z]|[.!?])", re.I)
_SINGLE_MARK = re.compile(r"(?P<open>(?<!\w)['‘](?=\S))|['’]")
_INTRO = re.compile(r"[,，:：—][ \t]{0,16}$")
QUOTED_PASSAGE = re.compile(
    r'“[^”]*”?|「[^」]*」?|『[^』]*』?|‘[^‘’]*’|"[^"]*"?'
    r"|(?<!\w)'(?=\S)[^']+'(?!\w)"
)
_DENIED = re.compile(r"(?:没[有能]?|未曾?|不曾?|并非|\b(?:not|never|no longer)\s+)$", re.I)
_CLAUSE = re.compile(r"[^，,。；;！？.!?\n]+")
_STATEMENT_END = re.compile(r"[。；;！？.!?\n]")
_NON_ASSERTION = re.compile(
    r"如果|假如|假设|倘若|仿佛|好像|如同|犹如|似乎|也许|据[说传]|听说|传闻|写[着道]|以为|可能|梦见|想象|想起"
    r"|\b(?:if|might|perhaps|reportedly|imagined|dreamed|as though)\b",
    re.I,
)


def _quote_marks(text: str) -> str:
    # A plural possessive can look exactly like a closing quote. Prefer
    # a definite closer. For an introduced quotation with none, keep its
    # last plausible delimiter. Do not pair an elision with a possessive.
    plain = _CONTRACTION.sub("_", text)
    marks = list(plain)
    expected, possible = "", -1
    for mark in _SINGLE_MARK.finditer(plain):
        at = mark.start()
        if mark["open"]:
            if possible >= 0:
                marks[possible] = plain[possible]
            expected, possible = "", -1
            if _INTRO.search(plain, max(0, at - 17), at):
                expected = "’" if mark[0] == "‘" else "'"
        elif _POSSESSIVE.match(plain, at):
            marks[at] = "_"
            if mark[0] == expected:
                possible = at
        elif mark[0] == expected:
            expected, possible = "", -1
    if possible >= 0:
        marks[possible] = plain[possible]
    return "".join(marks)


def mask_quoted_passages(text: str) -> str:
    """Keep clause offsets aligned with the original narration."""
    # Ignore contractions and plural possessives only while finding pairs.
    # Copy untouched words from the original, including their apostrophes.
    parts: list[str] = []
    start = 0
    for match in QUOTED_PASSAGE.finditer(_quote_marks(text)):
        parts.extend((text[start:match.start()], "。" * len(match[0])))
        start = match.end()
    return "".join(parts) + text[start:]


def _direct_control(body: str, direct: str) -> bool:
    # Consume one complete predicate per step. A quoted button is fine,
    # a quoted verb or an unmatched narrative tail invalidates the sequence.
    start, end = 0, len(body.rstrip("。！；.!;"))
    while start < end:
        command = _CONTROL.match(body, start, end)
        if not command or direct[command.start("action")] == "。":
            return False
        if command.end() == end:
            return True
        link = _CONTROL_LINK.match(body, command.end(), end)
        if not link:
            return False
        start = link.end()
    return False


def asserted_clause_matches(text: str, source: str) -> Iterator[re.Match[str]]:
    # A comma separates predicates, but does not end a report or condition.
    # Look at the original punctuation. Dots masking a quoted name are
    # placeholders, not evidence of an independent statement.
    end = 0
    qualified = False
    for clause in _CLAUSE.finditer(text):
        if _STATEMENT_END.search(source, end, clause.start()):
            qualified = False
        end = clause.end()
        qualified = qualified or bool(_NON_ASSERTION.search(clause[0]))
        if not qualified:
            yield clause


def asserted_clauses(text: str, source: str) -> Iterator[str]:
    for clause in asserted_clause_matches(text, source):
        yield clause.group()


def contains_interface_instruction(text: str) -> bool:
    return any(
        code == "game_control" and explicit
        for code, _, explicit in sentence_evidence(text, "")
    )


def sentence_evidence(text: str, era: str) -> Iterator[tuple[str, tuple[int, int], bool]]:
    """Yield rule, half-open sentence range and whether evidence supports an edit."""
    unquoted = mask_quoted_passages(text)
    for sentence in _SENTENCE.finditer(text):
        body = sentence.group().lstrip()
        if not body:
            continue
        span = sentence.end() - len(body), sentence.end()
        direct = unquoted[slice(*span)]
        if _direct_control(body, direct):
            yield "game_control", span, True
        elif _GAME_TERM.search(body) or _OPERATION.search(body):
            yield "game_term", span, False
        if _AUTHOR.search(body):
            yield "author_intrusion", span, _AUTHOR.search(direct) is not None
        if era in _ERA_USE:
            if any(
                not _DENIED.search(clause, max(0, match.start() - 24), match.start())
                for clause in asserted_clauses(direct, body)
                for match in _ERA_USE[era].finditer(clause)
            ):
                yield "era_action", span, True
            elif _ERA_TERM[era].search(body):
                yield "era_term", span, False
