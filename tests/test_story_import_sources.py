"""Source boundaries use real HTML and PDF bytes. No network or AI here."""

from io import BytesIO
from socket import AF_INET, SOCK_STREAM

import pytest


def pdf_bytes(*pages):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    pdf = PdfWriter()
    for lines in pages:
        page = pdf.add_blank_page(width=500, height=700)
        if lines is None:
            continue
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): pdf._add_object(font)})}
        )
        content = DecodedStreamObject()
        content.set_data(
            (
                "BT /F1 12 Tf 50 650 Td 18 TL "
                + " ".join(f"({line}) Tj T*" for line in lines)
                + " ET"
            ).encode()
        )
        page[NameObject("/Contents")] = pdf._add_object(content)
    buffer = BytesIO()
    pdf.write(buffer)
    return buffer.getvalue()


def test_pdf_reads_real_pages_through_incomplete_last_sentence_not_page_number():
    from src.services.story_import.source import read_pdf

    raw = pdf_bytes(
        ["The Pier 1 / 2", "Chapter 1 The last boat", "I gave her the four coins."],
        ["The Pier 2 / 2", "Chapter 2 The bell", 'She whispered: "If they ask,'],
        None,
    )
    chapters = read_pdf(raw)
    assert len(chapters) == 2
    assert chapters[0].text == "I gave her the four coins."
    assert chapters[-1].text == 'She whispered: "If they ask,'
    assert chapters[-1].title == "Chapter 2 The bell"


def test_pdf_bare_heading_never_swallows_a_wrapped_first_sentence():
    from src.services.story_import.source import pdf_chapters, read_pdf

    (english,) = read_pdf(pdf_bytes(["Chapter 1", "I took the", "key from the desk."]))
    assert english.title == "Chapter 1"
    assert english.text == "I took the key from the desk."
    (chinese,) = pdf_chapters(["第一章\n我从桌上拿起\n那把生锈的钥匙。"])
    assert chinese.title == "第一章"
    assert chinese.text == "我从桌上拿起那把生锈的钥匙。"
    # Body type can be larger than a page number too.
    (split,) = pdf_chapters(
        ["第一章\n我从桌上拿起\n第 1 页", "那把生锈的钥匙。"], display_lines=[[1], []]
    )
    assert split.title == "第一章"
    assert split.text == chinese.text


def test_real_pdf_retains_display_titles_and_every_first_sentence():
    from pathlib import Path

    from src.services.story_import.source import read_pdf

    chapters = read_pdf(Path("frontend/e2e/fixtures/huishuidu.pdf").read_bytes())
    assert [c.title for c in chapters] == ["第一章 最后一班", "第二章 缺角", "第三章 失物"]
    assert chapters[0].text.startswith("父亲失踪的第七年，镇上要拆回水渡了。")
    assert chapters[1].text.startswith("我拔了笔帽，笔尖悬在那个")
    assert chapters[2].text.startswith("铃还在响，婆婆先把伞收了。")
    assert chapters[2].text.endswith("明早八点要是有人来收钥匙，")


def test_pdf_chinese_wrap_titles_and_footers_do_not_drop_content():
    from src.services.story_import.source import pdf_chapters

    chapters = pdf_chapters(
        [
            "回水渡 未完稿 01 / 02\n第一章\n最后一班\n父亲失踪的第七年，镇上要拆回水\n渡了。\n我一直没走。",
            "回水渡 未完稿 02 / 02\n第二章 缺角\n他问：“明早八点要是有人来收钥匙，\n第 2 页",
            "",
        ],
        display_lines=[[2], [], []],
    )
    assert [c.title for c in chapters] == ["第一章 最后一班", "第二章 缺角"]
    assert chapters[0].text == "父亲失踪的第七年，镇上要拆回水渡了。\n\n我一直没走。"
    assert chapters[1].text == "他问：“明早八点要是有人来收钥匙，"


def test_browser_pdf_glyphs_keep_chapter_names_places_and_unfinished_dialogue():
    from src.services.story_import.source import pdf_chapters

    # Some embedded font maps use the radical with the same glyph. In particular
    # the simplified radical ⻚ has no Unicode compatibility decomposition.
    chapters = pdf_chapters(
        [
            "第⼀章 末班\n我在回⽔渡⻅到⽗亲。\n第 1 ⻚",
            "第⼆章 缺⻆\n⻩叔指着⻔上的①号牌，问：“如果明天还没找到，\n第 2 ⻚",
        ]
    )
    assert [c.title for c in chapters] == ["第一章 末班", "第二章 缺角"]
    assert chapters[0].text == "我在回水渡见到父亲。"
    assert chapters[1].text == "黄叔指着门上的①号牌，问：“如果明天还没找到，"


def test_pdf_ligatures_are_readable_without_rewriting_symbols_in_the_story():
    from src.services.story_import.source import pdf_chapters

    (chapter,) = pdf_chapters(["Chapter 1 The Oﬃce\nThe lights went oﬀ.\nI pressed Ⅳ，then"])
    assert chapter.title == "Chapter 1 The Office"
    assert chapter.text == "The lights went off.\n\nI pressed Ⅳ，then"


def test_toc_cover_and_explicit_publisher_pages_are_not_story_content():
    from src.services.story_import.source import pdf_chapters

    result = pdf_chapters(
        [
            "回水渡\n文 / 阿禾",
            "目录\n第一章 最后一班 …… 3\n第二章 缺角 …… 4",
            "第一章 最后一班\n我的手里只有一把钥匙。",
            "第二章 缺角\n周叔说：“明早要是有人来，",
            "版权页\n版权所有，未经许可不得转载。",
        ]
    )
    assert [c.title for c in result] == ["第一章 最后一班", "第二章 缺角"]
    assert result[-1].text.endswith("有人来，")


def test_chapter_header_repeated_on_the_next_page_does_not_create_a_second_chapter():
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(["第一章 最后一班\n我从口袋里取", "第一章 最后一班\n出那把钥匙。"])
    assert one.text == "我从口袋里取出那把钥匙。"


def test_unheaded_pdf_keeps_first_and_last_line_including_numbers():
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(["父亲说，只要你敲响三次，我就会回来。\n我的票号是", "0428"])
    assert one.text.startswith("父亲说")
    assert one.text.endswith("0428")


def test_footer_only_last_page_and_short_unfinished_line_are_not_a_title():
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(["第一章\n我走到渡口", "第 2 页"])
    assert one.title == "第一章"
    assert one.text == "我走到渡口"


def test_index_prefix_and_sequential_page_numbers_are_not_story_text():
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(["第一章 缓缓开门\n他把书放回抽屉。\n1", "我一直没走。\n2"])
    assert one.text == "他把书放回抽屉。\n\n我一直没走。"


@pytest.mark.parametrize(
    "ending",
    ["纸条上只写了一个日期 7/13", "That day was 7/13", "序列号是 A-99", "倒数到\n1"],
)
def test_unfinished_pdf_does_not_lose_clues_that_look_like_page_furniture(ending):
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(["第一章\n渡口最后的灯已经灭了。\n" + ending])
    assert one.text.endswith(ending.replace("\n", ""))


def test_pdf_pagination_uses_repetition_not_an_isolated_date_at_the_cut():
    from src.services.story_import.source import pdf_chapters

    (one,) = pdf_chapters(
        ["第一章\n我翻过那张票。\n旧渡口 1 / 2", "原定要走的那天是 2 / 2\n旧渡口 2 / 2"]
    )
    assert one.text == "我翻过那张票。\n\n原定要走的那天是 2 / 2"


def test_standalone_page_fraction_must_match_the_document():
    from src.services.story_import.source import pdf_chapters

    (story,) = pdf_chapters(["第一章\n我停下。\n1 / 1"])
    assert story.text == "我停下。"
    (date,) = pdf_chapters(["第一章\n我停下。\n1 / 9"])
    assert date.text.endswith("1 / 9")


@pytest.mark.parametrize(
    "bad", [b"hello", b"%PDF-1.4 fake", b"%PDF-1.4" + b"x" * (10 * 1024 * 1024)]
)
def test_damaged_or_oversized_pdf_never_becomes_a_story(bad):
    from src.services.story_import.source import ImportProblem, read_pdf

    with pytest.raises(ImportProblem):
        read_pdf(bad)


def test_image_only_pdf_is_not_silently_accepted():
    from src.services.story_import.source import ImportProblem, read_pdf

    with pytest.raises(ImportProblem, match="文字"):
        read_pdf(pdf_bytes(None))


HOST = "https://books.example"
TITLES = ["序章", "第一章 最后一班", "第二章 缺角", "第三章 回铃"]


def page(n, body, links="", book="回水渡"):
    return (
        f'<html><head><meta property="og:novel:book_name" content="{book}"></head>'
        f'<body><h1>{TITLES[n]}</h1><div id="content"><p>{body}</p>'
        '<script>坏数据</script><aside>评论</aside><div class="recommend">预告</div></div>'
        f"<nav>{links}</nav></body></html>"
    )


def read(pages, path, calls=None):
    from src.services.story_import.web import read_web

    def retrieve(url):
        assert url.startswith(HOST + "/")
        path = url[len(HOST) :]
        if calls is not None:
            calls.append(path)
        return pages[path]

    return read_web(HOST + path, retrieve=retrieve)


def test_link_walks_previous_chapters_including_prologue_never_follows_next_chapter():
    calls = []
    chapters = read(
        {
            "/a/c": page(2, "两声铃。", '<a href="b">上一章</a><a href="d">下一章</a>'),
            "/a/b": page(1, "四枚硬币。", '<a rel="prev" href="a">上一章</a>'),
            "/a/a": page(0, "很久以前。"),
        },
        "/a/c",
        calls,
    )
    assert [c.text for c in chapters] == ["很久以前。", "四枚硬币。", "两声铃。"]
    assert calls == ["/a/c", "/a/b", "/a/a"]


def test_paginated_target_and_prior_chapters_are_complete_and_ordered():
    pages = {
        "/a/b": page(1, "旧约。", '<a href="b_2">下一页</a>'),
        "/a/b_2": page(1, "买票。", '<a href="b">上一页</a><a href="c">下一章</a>'),
        "/a/c": page(2, "缺角。", '<a href="b">上一章</a><a href="c_2">下一页</a>'),
        "/a/c_2": page(2, "手指。", '<a href="c">上一页</a><a href="c_3">下一页</a>'),
        "/a/c_3": page(2, "铃声。", '<a href="c_2">上一页</a><a href="d">下一章</a>'),
    }
    chapters = read(pages, "/a/c_2")
    assert [c.text for c in chapters] == ["旧约。\n\n买票。", "缺角。\n\n手指。\n\n铃声。"]


def test_directory_only_reverse_order_stops_at_target_even_when_later_chapters_exist():
    calls = []
    pages = {
        "/a/b": page(1, "四枚硬币。"),
        "/a/c": page(2, "两声铃。", '<a href="./">目录</a>'),
        "/a/": '<ol><li><a href="d">第三章 剧透</a></li><li><a href="c">第二章 缺角</a></li>'
        '<li><a href="b">第一章 最后一班</a></li></ol>',
    }
    assert [c.text for c in read(pages, "/a/c", calls)] == ["四枚硬币。", "两声铃。"]
    assert calls == ["/a/c", "/a/", "/a/b"]


def test_first_chapter_excludes_adjacent_article_and_embedded_controls():
    (one,) = read(
        {
            "/story/1": "<h1>Chapter 1</h1><article><p>Hello!</p><nav>Next</nav>"
            "<p>Goodbye.</p></article><article><h2>Chapter 2</h2>Future</article>"
        },
        "/story/1",
    )
    assert one.text == "Hello!\n\nGoodbye."


def test_mobile_chapter_headings_ignore_embedded_buttons_and_stop_at_story_body():
    from src.services.story_import.web import read_web

    pages = {
        "/v2": '<title>渡口·第二回</title><h1><span><b>第二回 归来</b></span><a href="/note">注释</a></h1>'
        '<div class="contson"><p>阿禾把书放下。</p><p>周叔来了。</p></div>'
        '<a href="/v1">上一章</a><a href="/index">目录</a><a href="/v3">下一章</a>',
        "/v1": '<h1>第一回 交班</h1><div class="contson"><p>船停了。</p></div><a href="/index">目录</a>',
        "/index": '<a href="/v1">第一回 交班</a><a href="/v2">第二回 归来</a>',
    }
    result = read_web(HOST + "/v2", retrieve=lambda url: pages[url[len(HOST) :]].encode())
    assert [c.title for c in result] == ["第一回 交班", "第二回 归来"]
    assert result[-1].text == "阿禾把书放下。\n\n周叔来了。"


def test_book_heading_and_inline_next_chapter_controls_cannot_replace_the_target_ending():
    chapters = read(
        {
            "/novel/1": "<h1>回水渡</h1><article><h2>第一章 渡口</h2>灯熄了。</article>",
            "/novel/2": "<h1>回水渡</h1><article><h2>第二章 问路</h2><p>风停了。</p>"
            '<a href="1">上一章：第一章 渡口</a><a href="3">下一章：第三章 剧透</a></article>',
        },
        "/novel/2",
    )
    assert [(c.title, c.text) for c in chapters] == [
        ("第一章 渡口", "灯熄了。"),
        ("第二章 问路", "风停了。"),
    ]


def test_embedded_next_chapter_does_not_become_part_of_the_source():
    (one,) = read(
        {
            "/1": '<h1>第一章</h1><div id="content"><p>铃响了。</p>'
            "<h2>第二章 新的一天</h2><p>她终于见到了父亲。</p></div>"
        },
        "/1",
    )
    assert one.text == "铃响了。"


def test_shared_host_different_book_indices_are_not_concatenated():
    from src.services.story_import.source import ImportProblem

    with pytest.raises(ImportProblem):
        read(
            {
                "/1": page(1, "另一本。", '<a href="z">目录</a>'),
                "/2": page(2, "原书。", '<a href="1">上一章</a><a href="y">目录</a>'),
            },
            "/2",
        )


@pytest.mark.parametrize(
    "pages",
    [
        {"/a/c": page(2, "第二个夜晚。")},
        {"/a/c": page(2, "第二个夜晚。", '<a href="c">上一章</a>')},
        {
            "/a/c": page(2, "第二个夜晚。", '<a href="b">上一章</a>'),
            "/a/b": page(1, "请登录后继续阅读"),
        },
        {
            "/a/c": page(2, "第二个夜晚。", '<a href="b">上一章</a>'),
            "/a/b": page(1, "买票。", book="另一本书"),
        },
        {
            "/a/c": page(2, "第二个夜晚。", '<a href="b">上一章</a>'),
            "/a/b": page(1, "第二个夜晚。"),
        },
        {"/a/c": page(3, "第三晚。", '<a href="b">上一章</a>'), "/a/b": page(1, "买票。")},
        {"/a/c": page(2, "第二个夜晚。", '<a href="https://elsewhere.example/b">上一章</a>')},
        {"/a/c": page(1, "第一页。", '<a href="bad">下一页</a>'), "/a/bad": page(2, "另一章。")},
    ],
)
def test_missing_private_mixed_duplicate_or_looping_source_stops(pages):
    from src.services.story_import.source import ImportProblem

    with pytest.raises(ImportProblem):
        read(pages, "/a/c")


@pytest.mark.parametrize(
    "url",
    [
        "http://books.example/1",
        "https://user@books.example/a",
        "https://books.example:8443/1",
        "https://127.0.0.1/a",
        "file:///tmp/x",
        "https://[::1]/",
        "https://books.example\\@example.net/",
        "https://localhost/1",
    ],
)
def test_input_is_only_a_public_https_page(url):
    from src.services.story_import.source import ImportProblem
    from src.services.story_import.web import validate_url

    with pytest.raises(ImportProblem):
        validate_url(url)


def test_mixed_nonpublic_resolution_fails_before_connection(monkeypatch):
    from src.services.story_import import web
    from src.services.story_import.source import ImportProblem

    addresses = [(AF_INET, SOCK_STREAM, 6, "", (ip, 443)) for ip in ("93.184.216.34", "127.0.0.1")]
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *a, **kw: addresses)
    with pytest.raises(ImportProblem):
        web.public_address("books.example")


def test_site_enforces_robots_and_pins_https_peer_on_redirect(monkeypatch):
    from urllib3.response import HTTPResponse

    from src.services.story_import import fetch
    from src.services.story_import.source import ImportProblem

    seen = []

    class Pool:
        def __init__(self, peer, **kw):
            assert peer == "93.184.216.34"
            assert kw["server_hostname"] == kw["assert_hostname"] == "books.example"
            assert kw["cert_reqs"] == "CERT_REQUIRED"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def urlopen(self, method, path, **kwargs):
            seen.append(path)
            assert kwargs["redirect"] is False
            assert kwargs["headers"]["Host"] == "books.example"
            if path == "/robots.txt":
                return HTTPResponse(
                    BytesIO(b"User-agent: *\nDisallow: /private\n"),
                    status=200,
                    preload_content=False,
                )
            if path in ("/latest", "/contents"):
                return HTTPResponse(
                    BytesIO(b""),
                    status=302,
                    preload_content=False,
                    headers={"Location": "/book/2" if path == "/latest" else "/book/index"},
                )
            if path.startswith("/book/"):
                html = {
                    "/book/2": '<h1>第二章</h1><article>灯灭了。</article><a href="/contents">目录</a>',
                    "/book/index": '<a href="1">第一章</a><a href="2">第二章</a>',
                    "/book/1": "<h1>第一章</h1><article>灯亮了。</article>",
                }[path]
                return HTTPResponse(
                    BytesIO(html.encode()),
                    status=200,
                    preload_content=False,
                    headers={"Content-Type": "text/html"},
                )
            location = "/private" if path == "/public" else "https://external.example/abc"
            return HTTPResponse(
                BytesIO(b""), status=302, headers={"Location": location}, preload_content=False
            )

    monkeypatch.setattr(fetch, "public_address", lambda host: "93.184.216.34")
    monkeypatch.setattr(fetch.urllib3, "HTTPSConnectionPool", Pool)
    site = fetch.Site("books.example")
    for path in ("/private", "/public", "/redirect"):
        with pytest.raises(ImportProblem):
            site(HOST + path)
    assert seen == ["/robots.txt", "/public", "/redirect"]
    from src.services.story_import.web import read_web

    site.delay = 0
    chapters = read_web(HOST + "/latest", retrieve=site)
    assert [c.text for c in chapters] == ["灯亮了。", "灯灭了。"]
    assert seen[3:] == ["/latest", "/book/2", "/contents", "/book/index", "/book/1"]
