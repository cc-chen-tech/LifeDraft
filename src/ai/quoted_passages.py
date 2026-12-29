"""Quotation boundaries shared by policy evidence and summary recovery."""

from __future__ import annotations

import re
from collections.abc import Iterator

# Single marks can also signal elision. Require a pair before masking prose.
_CONTRACTION = re.compile(r"(?<=[a-z])['’](?=[a-z])", re.I)
_POSSESSIVE = re.compile(r"(?<=[a-z]s)['’](?=[ \t]+[a-z]|[.!?])", re.I)
_SINGLE_MARK = re.compile(r"(?P<open>(?<!\w)['‘](?=\S))|['’]")
_INTRO = re.compile(r"[,，:：—][ \t]{0,16}$")
_SINGLE_PAIR = r"‘[^‘’]*’|(?<!\w)'(?=\S)[^']+'(?!\w)"
# Policy also masks unfinished quotes. Summary cuts require a complete
# pair, and a measurement mark after a digit cannot start one.
_MASK = re.compile(r'“[^”]*”?|「[^」]*」?|『[^』]*』?|"[^"]*"?' + "|" + _SINGLE_PAIR)
_DIALOGUE = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|(?<!\d)"[^"]*"' + "|" + _SINGLE_PAIR)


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


def quoted_passages(text: str, *, closed: bool = False) -> Iterator[re.Match[str]]:
    """Find quotations at original offsets without mistaking ordinary apostrophes for delimiters."""
    pattern = _DIALOGUE if closed else _MASK
    return pattern.finditer(_quote_marks(text))
