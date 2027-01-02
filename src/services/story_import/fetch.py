"""Read public, same-origin HTML only. No implicit redirects, proxies, cookies or subresources."""

import ipaddress
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote, urldefrag, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import urllib3

from .source import ImportProblem

BAD_URL = "请填写公开的 HTTPS 故事章节链接。"
UNAVAILABLE = "站点不允许读取或页面暂时无法访问，请换用公开章节链接或文字版 PDF。"
MAX_HTML = 2 * 1024 * 1024
AGENT = "Story101Reader"


def validate_url(raw: str, origin: Optional[str] = None) -> str:
    try:
        url = urlsplit(raw)
        host = (url.hostname or "").encode("idna").decode("ascii").lower()
        if (
            len(raw) > 2048
            or re.search(r"[\x00-\x20\\\x7f]", raw)
            or url.scheme != "https"
            or url.port not in (None, 443)
            or url.username is not None
            or not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z][a-z0-9-]{0,62}", host)
            or (origin and host != origin)
        ):
            raise ValueError
        return urlunsplit(
            (
                "https",
                host,
                quote(url.path or "/", safe="/%:@+,;="),
                quote(url.query, safe="=&%+,;:/?@"),
                "",
            )
        )
    except (ValueError, UnicodeError):
        raise ImportProblem(BAD_URL) from None


def public_address(host: str) -> str:
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(row[4][0]) for row in records]
    if not ips or any(
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or (isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))
        for ip in ips
    ):
        raise ImportProblem(BAD_URL)
    return str(min(ips, key=lambda ip: ip.version))


@dataclass(frozen=True)
class Document:
    url: str
    body: bytes


class Site:
    """The upstream TCP peer is fixed before request construction, including on redirects."""

    def __init__(self, host: str, check: Callable[[], None] = lambda: None):
        self.check = check
        self.host = host
        self.deadline = time.monotonic() + 150
        self.remaining = 32 * 1024 * 1024
        self.robots = RobotFileParser()
        self.next_request = 0.0
        self.delay = 0.25
        data = self._get(f"https://{host}/robots.txt", robots=True)
        self.robots.parse(data.body.decode("utf-8-sig", "replace").splitlines())
        delay = self.robots.crawl_delay(AGENT)
        if delay:
            self.delay = float(delay)
        limit = self.robots.request_rate(AGENT)
        if limit and limit.requests:
            self.delay = max(self.delay, limit.seconds / limit.requests)

    def _get(self, url: str, *, robots: bool = False) -> Document:
        for _ in range(4):
            url = validate_url(urldefrag(url).url, self.host)
            if not robots and not self.robots.can_fetch(AGENT, url):
                raise ImportProblem(UNAVAILABLE)
            if max(time.monotonic(), self.next_request) >= self.deadline:
                raise ImportProblem(UNAVAILABLE)
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.check()
            peer = public_address(self.host)
            parts = urlsplit(url)
            path = urlunsplit(("", "", parts.path, parts.query, ""))
            with urllib3.HTTPSConnectionPool(
                peer,
                port=443,
                server_hostname=self.host,
                assert_hostname=self.host,
                cert_reqs="CERT_REQUIRED",
                timeout=urllib3.Timeout(connect=4, read=6),
            ) as pool:
                with pool.urlopen(
                    "GET",
                    path,
                    preload_content=False,
                    retries=False,
                    redirect=False,
                    headers={"Host": self.host, "User-Agent": AGENT, "Accept-Encoding": "identity"},
                ) as response:
                    self.next_request = time.monotonic() + self.delay
                    redirect = response.get_redirect_location()
                    if redirect:
                        url = urljoin(url, str(redirect))
                        continue
                    if robots and response.status in (404, 410):
                        return Document(url, b"")
                    mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if (
                        response.status != 200
                        or (not robots and mime not in ("text/html", "application/xhtml+xml"))
                        or response.headers.get("Content-Encoding", "identity").lower()
                        != "identity"
                    ):
                        raise ImportProblem(UNAVAILABLE)
                    body = bytearray()
                    for block in response.stream(64 * 1024, decode_content=False):
                        self.remaining -= len(block)
                        if (
                            self.remaining < 0
                            or time.monotonic() > self.deadline
                            or len(body) + len(block) > MAX_HTML
                        ):
                            raise ImportProblem(UNAVAILABLE)
                        body.extend(block)
                    return Document(url, bytes(body))
        raise ImportProblem(UNAVAILABLE)

    def __call__(self, url: str) -> Document:
        return self._get(url)
