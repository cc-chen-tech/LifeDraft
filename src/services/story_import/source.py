"""Bounded source chapters. Nothing here calls a model or writes to a game."""

import json
import re
import subprocess  # nosec B404
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

import pypdf

MAX_BYTES = 10 * 1024 * 1024
MAX_CHAPTERS = 120
MAX_CHARS = 300_000
MAX_PAGES = 500
TOO_LONG = "一次最多读取 120 章、30 万字或 500 页，请缩小范围后再试。"
NO_TEXT = "无法读全正文，请上传含可复制文字的 PDF。"
INCOMPLETE = "无法确认章节完整，请换用能读全前文的章节链接，或上传包含前文的 PDF。"


class ImportProblem(ValueError):
    """Only fixed, safe-to-display error messages belong here."""


@dataclass(frozen=True)
class Chapter:
    title: str
    text: str


_NUMBER = r"[0-9零〇一二两三四五六七八九十百千]+"
_HEADING = re.compile(
    rf"^(?:第\s*({_NUMBER})\s*[章节回]|chapter\s+(\d+)\b|序[章言幕]|序(?=$|[\s:：·])|楔子|引子|prologue\b)",
    re.I,
)


def chapter_number(title: str) -> Optional[int]:
    match = _HEADING.match(title.strip())
    if not match:
        return None
    digits = match.group(1) or match.group(2)
    if not digits:
        return 0
    if digits.isdigit():
        return int(digits)
    total = value = 0
    for char in digits.replace("两", "二").replace("〇", "零"):
        if char in "十百千":
            total += (value or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            value = 0
        else:
            value = value * 10 + "零一二三四五六七八九".index(char)
    return total + value


def validate_chapters(chapters: list[Chapter]) -> list[Chapter]:
    if not chapters or not any(c.text.strip() for c in chapters):
        raise ImportProblem(NO_TEXT)
    if len(chapters) > MAX_CHAPTERS or sum(len(c.text) for c in chapters) > MAX_CHARS:
        raise ImportProblem(TOO_LONG)
    seen: set[str] = set()
    last = None
    for chapter in chapters:
        body = re.sub(r"\s", "", chapter.text)
        number = chapter_number(chapter.title)
        if (
            not body
            or body in seen
            or "\x00" in body
            or body.count("�") > len(body) / 100
            or (number is not None and last is not None and number != last + 1)
        ):
            raise ImportProblem(INCOMPLETE)
        last = number
        seen.add(body)
    return chapters


def _prose(lines: list[str]) -> str:
    paragraphs: list[str] = []
    for line in lines:
        if not line:
            if paragraphs and paragraphs[-1]:
                paragraphs.append("")
        elif (
            not paragraphs
            or not paragraphs[-1]
            or re.search(r'[。？！!?…」”】."]$', paragraphs[-1])
        ):
            paragraphs.append(line)
        else:
            sep = " " if paragraphs[-1][-1].isascii() and line[0].isascii() else ""
            paragraphs[-1] += sep + line
    return "\n\n".join(p for p in paragraphs if p)


_PAGE = re.compile(r"第\s*\d+\s*页|[-—]\s*\d+\s*[-—]|Page\s+\d+(?: of \d+)?", re.I)
_COUNTER = re.compile(r"(?:(.{1,90})\s+)?(\d{1,4})\s*/\s*(\d{1,4})")


def _page_numbers(pages: list[list[str]]) -> set[tuple[int, int]]:
    """Require layout evidence before treating a date or lone number as pagination."""
    marks: set[tuple[int, int]] = set()
    patterns: dict[tuple[int, str, str], list[int]] = {}
    for i, rows in enumerate(pages, 1):
        if not rows:
            continue
        for edge in (0, -1):
            line = rows[edge]
            if _PAGE.fullmatch(line):
                marks.add((i, edge))
            elif line == str(i) and len(rows) > 1:
                patterns.setdefault((edge, "", ""), []).append(i)
            elif match := _COUNTER.fullmatch(line):
                prefix, number, total = match.groups()
                if int(number) != i or i > int(total):
                    continue
                if (not prefix and int(total) == len(pages)) or (
                    edge == 0 and len(rows) > 1 and _HEADING.match(rows[1])
                ):
                    marks.add((i, edge))
                patterns.setdefault((edge, prefix or "", total), []).append(i)
    for (edge, _, _), indices in patterns.items():
        if len(indices) > 1:
            marks.update((i, edge) for i in indices)
    return marks


# Browser PDFs can map ordinary Han characters to visually identical radicals.
# Fold just those glyphs and Latin ligatures. Normalizing all prose would also
# change punctuation, circled numbers and other potentially meaningful clues.
_PDF_GLYPHS: dict[int, Union[str, int]] = {
    code: unicodedata.normalize("NFKC", chr(code))
    for code in (*range(0x2E80, 0x2FD6), *range(0xFB00, 0xFB07))
}
# These additional glyph pairs from Chromium's embedded font maps do not
# decompose under NFKC, including the page marker used by Chinese footers.
_PDF_GLYPHS.update(
    str.maketrans(
        "⺃⺎⺏⺐⺒⺓⺔⺕⺙⺛⺞⺠⺢⺤⺦⺨⺫⺯⺱⺹⺺⺾⻁⻃⻄⻅⻆⻉⻋⻌"
        "⻑⻒⻓⻔⻖⻘⻙⻚⻛⻜⻝⻟⻢⻣⻤⻥⻦⻧⻨⻩⻪⻫⻬⻭⻮⻰⻱⻲",
        "乚兀尣尢巳幺彑彐攵旡歺民氺爫丬犭罒糹罓耂肀艹虎覀西见角贝车辶"
        "長镸长门阝青韦页风飞食飠马骨鬼鱼鸟卤麦黄黾斉齐歯齿龙龜亀",
    )
)


def _body_lines(pages: list[str], display_lines: Optional[list[list[int]]]) -> list[str]:
    """Discard only recognizable front/back matter, not a short last line."""
    lines: list[str] = []
    header = ""
    layout = [
        [line.strip() for line in page.translate(_PDF_GLYPHS).strip().splitlines()] for page in pages
    ]
    marks = _page_numbers(layout)
    for i, rows in enumerate(layout, 1):
        if not rows:
            continue
        # A short first line can just be wrapped prose. Join a separate
        # subtitle only with explicit typographic evidence on this page.
        if display_lines:
            for index in display_lines[i - 1]:
                if not 0 < index < len(rows) - 1 or not _HEADING.fullmatch(rows[index - 1]):
                    continue
                label = rows[index]
                following = rows[index + 1]
                if (
                    0 < len(label) <= 15
                    and not _HEADING.match(label)
                    and not _HEADING.match(following)
                    and not _PAGE.fullmatch(following)
                    and not (index == len(rows) - 2 and (i, -1) in marks)
                    and not re.search(r"[。！？；，：“”.,!?\d]", label)
                ):
                    rows[index - 1] += " " + label
                    rows[index] = ""
        for pos in (0, -1):
            if rows and (i, pos) in marks:
                rows.pop(pos)
        if not any(rows):
            continue
        clean = [r for r in rows if r]
        if (
            not lines
            and len(clean) <= 4
            and i < len(pages)
            and all(len(r) < 60 for r in clean)
            and any(re.match(r"^(?:作者[：:]|文\s*/|著者[：:]|by\s+)", r, re.I) for r in clean)
            and not any(_HEADING.match(r) or re.search(r"[。！？]", r) for r in clean)
        ):
            continue
        if (
            not lines
            and re.fullmatch(r"目\s*[录錄]|(?:table of )?contents", clean[0], re.I)
            and i < len(pages)
            and all(
                len(r) < 100 and _HEADING.match(r) and not re.search(r"[。！？]", r)
                for r in clean[1:]
            )
        ):
            continue
        if (
            lines
            and clean[0] in ("版权页", "版權頁", "Copyright")
            and re.search(r"版权所有|版權所有|ISBN|All rights reserved", pages[i - 1], re.I)
        ):
            continue
        if header and rows[0] == header and len(rows) > 1:
            rows.pop(0)
        for row in rows:
            if _HEADING.match(row) and len(row) <= 90 and not re.search(r"[。！？；，]", row):
                header = row
        lines.extend(rows)
    return lines


def pdf_chapters(
    pages: list[str], *, display_lines: Optional[list[list[int]]] = None
) -> list[Chapter]:
    lines = _body_lines(pages, display_lines)
    chapters: list[Chapter] = []
    title = ""
    body: list[str] = []
    for line in lines:
        match = _HEADING.match(line)
        if match and len(line) <= 90 and not re.search(r"[。！？；，]", line):
            if title or any(body):
                chapters.append(Chapter(title or "开篇", _prose(body)))
            title, body = line, []
        else:
            body.append(line)
    if title or body:
        chapters.append(Chapter(title or "开篇", _prose(body)))
    return validate_chapters(chapters)


def read_pdf(raw: bytes) -> list[Chapter]:
    if len(raw) > MAX_BYTES or not raw.startswith(b"%PDF-"):
        raise ImportProblem("请上传不超过 10 MB 的 PDF 文件。")
    try:
        # Absolute interpreter and trusted reader. Uploaded bytes travel only on stdin.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                "-I",
                str(Path(__file__).with_name("pdf_worker.py")),
                str(Path(pypdf.__file__).resolve().parent.parent),
                str(MAX_PAGES),
                str(MAX_CHARS),
            ],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=25,
            env={},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ImportProblem("PDF 读取超时，请换用较小的文字版 PDF。") from None
    if result.returncode == 2:
        raise ImportProblem("请上传未加密的 PDF。")
    if result.returncode == 3:
        raise ImportProblem(TOO_LONG)
    if result.returncode:
        raise ImportProblem(NO_TEXT)
    pages = json.loads(result.stdout)
    return pdf_chapters(
        [page["text"] for page in pages], display_lines=[page["display"] for page in pages]
    )
