"""Follow chapter navigation, never guesses based on numbers in URLs."""

import re
import socket  # re-exported for network boundary tests
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import urllib3
from bs4 import BeautifulSoup, Tag

from .fetch import UNAVAILABLE, Site, public_address, validate_url
from .source import (INCOMPLETE, MAX_CHAPTERS, MAX_CHARS, TOO_LONG, Chapter,
                     ImportProblem, chapter_number, validate_chapters)

__all__ = ["read_web", "validate_url", "public_address", "socket"]
_PAGE_SUFFIX = re.compile(r"\s*[(（\[]?\s*(\d+)\s*/\s*(\d+)\s*[)）\]]?$")
_RESTRICTED = re.compile(
    r"(登录|登入|订阅|购买|付费|充值|解锁).{0,10}(继续|阅读|查看|章节|本章)|"
    r"(试读结束|本章未完.{0,8}下页|剩余内容需|仅展示部分|付费章节|VIP章节|请先登录|"
    r"(?:subscribe|sign in|log in) to (?:continue|read))",
    re.I,
)
_CONTROLS = {
    "previous": {
        "上一章",
        "上章",
        "上一回",
        "previouschapter",
        "prevchapter",
        "previous",
        "前一章",
        "上一节",
    },
    "back": {"上一页", "上页", "previouspage", "prevpage"},
    "more": {"下一页", "下页", "nextpage"},
    "index": {
        "目录",
        "章节目录",
        "返回目录",
        "回目录",
        "全部章节",
        "tableofcontents",
        "contents",
        "目錄",
    },
}
_ARTICLE = (
    "#chaptercontent",
    "#chapterContent",
    "#chapter-content",
    "#nr1",
    "#txt",
    "#book_text",
    ".chapter-content",
    ".chapterContent",
    ".read-content",
    ".readcontent",
    ".entry-content",
    ".book-content",
    ".chapter-body",
    ".contson",
    "[itemprop=articleBody]",
    "article",
    "#content",
    "main",
)


@dataclass
class Page:
    title: str
    book: str
    text: str
    links: dict[str, str]
    position: tuple[int, int] | None


def _dom(raw: str | bytes) -> BeautifulSoup:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except UnicodeError:
            pass  # allow a declared legacy encoding
    return BeautifulSoup(raw, "html.parser")


def _control(link: Tag) -> str | None:
    label = re.sub(
        r"[\s<>«»‹›→←【】《》]", "", link.get_text() or str(link.get("aria-label", ""))
    ).lower()
    for key, names in _CONTROLS.items():
        if label in names:
            return key
    if "prev" in (link.get("rel") or []) and not re.search(r"下一|next", label):
        return "previous"
    return None


def _page(dom: BeautifulSoup, url: str) -> Page:
    heading = dom.select_one(".chapter-title, #chaptertitle, h1, .read-title, .chapter-name")
    if not heading:
        heading = dom.select_one("h2, title")
    if not heading:
        raise ImportProblem(INCOMPLETE)
    for action in heading.select("a, button, script, small"):
        if action.get_text(strip=True) != heading.get_text(strip=True):
            action.decompose()
    title = heading.get_text(" ", strip=True)
    match = _PAGE_SUFFIX.search(title)
    pos = (int(match[1]), int(match[2])) if match else None
    title = _PAGE_SUFFIX.sub("", title).strip()
    if not title or len(title) > 180:
        raise ImportProblem(INCOMPLETE)
    book_name = dom.select_one('meta[property="og:novel:book_name"], meta[name="book_name"]')
    book = str(book_name.get("content", "")).strip() if book_name else ""
    links: dict[str, str] = {}
    for a in dom.select("a[href], link[rel=prev][href]"):
        key = _control(a)
        if not key:
            continue
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:")) or a.get("aria-disabled") == "true":
            continue
        target = urljoin(url, href)
        if key in links and links[key] != target:
            raise ImportProblem(INCOMPLETE)
        links[key] = target
        if a.name == "a":
            a.decompose()
    root = next((tag for sel in _ARTICLE if (tag := dom.select_one(sel))), None)
    if root is None:
        raise ImportProblem(INCOMPLETE)
    for tag in root.select(
        "style, script, noscript, template, svg, aside, form, nav, footer, header, iframe, "
        "h1, .chapter-title, .chapter-name, .recommend, .ads, .advertisement, .comments, "
        "#comments, .pagination, .navigation, .next-chapter, [hidden], [aria-hidden=true]"
    ):
        tag.decompose()
    for br in root.select("br"):
        br.replace_with("\n")
    for block in root.select("p, div, blockquote, li"):
        block.insert_before("\n")
        block.insert_after("\n")
    lines = [line.strip() for line in root.get_text().splitlines() if line.strip()]
    if lines and lines[0] == title:
        lines.pop(0)
    body = "\n\n".join(lines)
    if not body or _RESTRICTED.search(body):
        raise ImportProblem(INCOMPLETE)
    return Page(title, book, body, links, pos)


def _earlier(directory: BeautifulSoup, base: str, target: str, host: str) -> list[str]:
    entries: dict[str, int] = {}
    for link in directory.select("a[href]"):
        number = chapter_number(link.get_text(" ", strip=True)[:180])
        if number is None:
            continue
        path = validate_url(urljoin(base, str(link["href"])), host)
        entries[path] = number
    if target not in entries:
        raise ImportProblem(INCOMPLETE)
    ordered = list(entries)
    if entries[ordered[0]] > entries[ordered[-1]]:
        ordered.reverse()
    earlier = ordered[: ordered.index(target)]
    if len(earlier) >= MAX_CHAPTERS:
        raise ImportProblem(TOO_LONG)
    return earlier


class Reader:
    def __init__(
        self, host: str, retrieve: Callable[[str], str | bytes], check: Callable[[], None]
    ):
        self.host = host
        self.retrieve = retrieve
        self.check = check
        self.visited: set[str] = set()
        self.book = ""
        self.directory = ""
        self.chars = 0

    def fetch(self, url: str) -> BeautifulSoup:
        url = validate_url(url, self.host)
        if url in self.visited or len(self.visited) >= 500:
            raise ImportProblem(INCOMPLETE)
        self.visited.add(url)
        self.check()
        return _dom(self.retrieve(url))

    def page(self, url: str) -> Page:
        page = _page(self.fetch(url), url)
        if self.book and page.book and self.book != page.book:
            raise ImportProblem(INCOMPLETE)
        self.book = self.book or page.book
        index = page.links.get("index")
        if index:
            canonical = validate_url(index, self.host)
            if self.directory and canonical != self.directory:
                raise ImportProblem(INCOMPLETE)
            self.directory = canonical
        self.chars += len(page.text)
        if self.chars > MAX_CHARS:
            raise ImportProblem(TOO_LONG)
        return page

    def chapter(self, url: str) -> tuple[Chapter, str, dict[str, str]]:
        page = self.page(url)
        first_url = url
        parts = [page]
        for edge, direction in ((0, "back"), (-1, "more")):
            while link := parts[edge].links.get(direction):
                extra = self.page(link)
                if extra.title != page.title or len(parts) >= 32:
                    raise ImportProblem(INCOMPLETE)
                if direction == "back":
                    first_url = link
                    parts.insert(0, extra)
                else:
                    parts.append(extra)
        for idx, part in enumerate(parts, 1):
            if part.position and (idx, len(parts)) != part.position:
                raise ImportProblem(INCOMPLETE)
        if len(set(p.text for p in parts)) != len(parts):
            raise ImportProblem(INCOMPLETE)
        chapter = Chapter(page.title, "\n\n".join(p.text for p in parts))
        return chapter, first_url, parts[0].links

    def read(self, target: str) -> list[Chapter]:
        chapters: list[Chapter] = []
        while True:
            if len(chapters) >= MAX_CHAPTERS:
                raise ImportProblem(TOO_LONG)
            chapter, start, links = self.chapter(target)
            chapters.insert(0, chapter)
            if "previous" in links and links["previous"] != links.get("index"):
                target = links["previous"]
                continue
            if "index" in links and chapter_number(chapter.title) != 0:
                index = links["index"]
                paths = _earlier(self.fetch(index), index, validate_url(start), self.host)
                if len(paths) + len(chapters) > MAX_CHAPTERS:
                    raise ImportProblem(TOO_LONG)
                chapters = [self.chapter(path)[0] for path in paths] + chapters
            break
        if chapter_number(chapters[0].title) not in (0, 1):
            raise ImportProblem(INCOMPLETE)
        return validate_chapters(chapters)


def read_web(
    url: str,
    *,
    retrieve: Callable[[str], str | bytes] | None = None,
    check: Callable[[], None] = lambda: None,
) -> list[Chapter]:
    url = validate_url(url)
    host = urlsplit(url).netloc
    try:
        check()
        return Reader(host, retrieve or Site(host), check).read(url)
    except ImportProblem:
        raise
    except (OSError, urllib3.exceptions.HTTPError, ValueError, RecursionError):
        raise ImportProblem(UNAVAILABLE) from None
