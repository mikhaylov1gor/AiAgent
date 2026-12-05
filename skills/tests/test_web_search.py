import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import urlsplit

from core.tools import ToolRegistry
from core.tools.base import ToolError
from skills import cli, http
from skills.web_search import (
    WebSearchTool, FetchUrlTool, extract_page, html_to_text, main, normalize_url, parse_duckduckgo,
    parse_rss, search_bing, search_duckduckgo, search_wikipedia,
)

BING_RSS = b"""<?xml version="1.0" encoding="utf-8" ?>
<rss version="2.0"><channel><title>Bing: python unittest</title><link>http://www.bing.com:80/search?q=python+unittest</link>
<description>Zoekresultaten</description>
<item><title>Welcome to Python.org</title><link>https://www.python.org/</link>
<description>Experienced programmers &lt;strong&gt;in any other language&lt;/strong&gt; can pick up Python very quickly.</description>
<pubDate>vr, 04 dec 2026 12:57:00 GMT</pubDate></item>
<item><title>Download Python | Python.org</title><link>https://www.python.org/downloads/?utm_source=bing&amp;utm_medium=rss&amp;x=1</link>
<description>Download Python.</description></item>
<item><title>Maps</title><link>https://www.bing.com/maps</link><description>Maps</description></item>
<item><title>Same page</title><link>https://WWW.Python.org/#top</link><description>duplicate</description></item>
</channel></rss>"""

DDG_HTML = """<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fduckduckgo.com%2Fy.js%3Fad_domain%3Damazon.com%26ad_provider%3Dbingv7aa&amp;rut=2dcb">Low priced Learning Python Books</a>
<a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fduckduckgo.com%2Fy.js%3Fad_domain%3Damazon.com&amp;rut=2dcb">Find deals</a>
<div class="result__body"><h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Funittest.html&amp;rut=9648">unittest &mdash; Unit testing framework</a></h2>
<a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Funittest.html&amp;rut=9648">A test case is the individual unit of testing.</a></div>"""

DDG_LITE = """<a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Frealpython.com%2Fpython-unittest%2F&amp;rut=bb1b" class='result-link'>Python&#x27;s unittest: Writing Unit Tests</a>
<tr><td class='result-snippet'>Unit tests are a way to <b>test</b> code.</td></tr>
<a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.geeksforgeeks.org%2Fpython%2Funittest%2F&amp;rut=b1ac" class='result-link'>Python Unittest Tutorial</a>
<td class='result-snippet'>Second snippet</td>"""

WIKI = {"query": {"search": [
    {"title": "Python (programming language)", "snippet": "<span class=\"searchmatch\">Python</span> is a language."},
    {"title": "Colt Python", "pageid": 2},
]}}

PAGE = """<!doctype html><html><head><title>Документация &amp; справка</title><style>p{color:red}</style>
<script>var x = "<p>not text</p>";</script></head><body>
<header><nav><a href="/">Меню</a><a href="/news">Новости</a></nav></header>
<main><h1>Заголовок</h1><p>Первый <b>абзац</b> с текстом.</p><ul><li>пункт один</li><li>пункт два</li></ul></main>
<footer>© 2026</footer></body></html>"""


from skills.tests.support import execute, reply, scripted


class ParseTest(unittest.TestCase):
    def test_bing_rss_keeps_every_item_verbatim(self):
        items = parse_rss(BING_RSS)
        self.assertEqual([item["url"] for item in items], [
            "https://www.python.org/",
            "https://www.python.org/downloads/?utm_source=bing&utm_medium=rss&x=1",
            "https://www.bing.com/maps", "https://WWW.Python.org/#top"])
        self.assertEqual(items[0]["title"], "Welcome to Python.org")
        self.assertEqual(items[0]["snippet"], "Experienced programmers in any other language can pick up Python very quickly.")

    def test_duckduckgo_markup_without_ads(self):
        self.assertEqual(parse_duckduckgo(DDG_HTML), [{
            "title": "unittest — Unit testing framework",
            "url": "https://docs.python.org/3/library/unittest.html",
            "snippet": "A test case is the individual unit of testing.",
        }])
        lite = parse_duckduckgo(DDG_LITE)
        self.assertEqual([(item["title"], item["url"], item["snippet"]) for item in lite], [
            ("Python's unittest: Writing Unit Tests", "https://realpython.com/python-unittest/", "Unit tests are a way to test code."),
            ("Python Unittest Tutorial", "https://www.geeksforgeeks.org/python/unittest/", "Second snippet"),
        ])
        self.assertEqual(parse_duckduckgo("<html><body>Unfortunately, bots use DuckDuckGo too.</body></html>"), [])

    def test_normalize_url(self):
        for url, expected in (
                ("HTTPS://Example.com/a?b=1&utm_source=x&fbclid=y#frag", "https://example.com/a?b=1"),
                ("//host/path", "https://host/path"), ("ftp://host/", ""), ("not a url", ""), ("", "")):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), expected)


class SourceTest(unittest.TestCase):
    def test_bing_uses_the_market_of_the_query(self):
        fetch, calls = scripted(reply(BING_RSS, "text/xml"), reply(BING_RSS, "text/xml"))
        self.assertEqual(len(search_bing(fetch, "расписание ТГУ", 4)), 4)
        self.assertEqual(len(search_bing(fetch, "python asyncio", 4)), 4)
        for (method, url, options), market in zip(calls, ("ru-RU", "en-US")):
            query = dict(part.split("=", 1) for part in urlsplit(url).query.split("&"))
            self.assertEqual((method, query["format"], query["mkt"], options["timeout"]), ("GET", "rss", market, 12))

    def test_duckduckgo_tries_lite_then_html_and_notices_a_block(self):
        fetch, calls = scripted(reply(DDG_LITE))
        self.assertEqual(len(search_duckduckgo(fetch, "q", 5)), 2)
        self.assertEqual(len(calls), 1)
        fetch, calls = scripted(reply("<html>anomaly</html>", status=202), reply(DDG_HTML))
        self.assertEqual(len(search_duckduckgo(fetch, "q", 5)), 1)
        self.assertEqual([urlsplit(url).hostname for _, url, _ in calls], ["lite.duckduckgo.com", "html.duckduckgo.com"])
        fetch, _ = scripted(reply("<html>anomaly</html>", status=202), reply("<html>anomaly</html>", status=202))
        self.assertEqual(search_duckduckgo(fetch, "q", 5), [])

    def test_wikipedia_picks_the_language_and_builds_links(self):
        fetch, calls = scripted(reply(json.dumps(WIKI), "application/json"), reply(json.dumps(WIKI), "application/json"))
        ru = search_wikipedia(fetch, "питон язык", 2)
        en = search_wikipedia(fetch, "python language", 2)
        self.assertEqual((ru[0]["url"], ru[0]["snippet"]), ("https://ru.wikipedia.org/wiki/Python_(programming_language)", "Python is a language."))
        self.assertTrue(en[0]["url"].startswith("https://en.wikipedia.org/wiki/"))
        self.assertIn("srsearch=python+language", calls[1][1])
        self.assertIn("srlimit=2", calls[0][1])


class PageTextTest(unittest.TestCase):
    def test_content_of_the_page_without_chrome(self):
        self.assertEqual(extract_page(PAGE),
                         ("Документация & справка", "Заголовок\n\nПервый абзац с текстом.\n\nпункт один\n\nпункт два"))

    def test_page_without_landmarks_keeps_its_text(self):
        page = ("<html><head><title>Статья</title></head><body><nav><a>Меню</a><a>Ещё</a></nav>"
                "<p>Первый абзац достаточно длинного текста статьи.</p><p>Второй абзац.</p></body></html>")
        self.assertEqual(extract_page(page), ("Статья", "Первый абзац достаточно длинного текста статьи.\n\nВторой абзац."))

    def test_unclosed_menu_tag_does_not_swallow_the_page(self):
        body = "".join(f"<p>Абзац номер {n} с обычным текстом страницы.</p>" for n in range(20))
        title, text = extract_page(f"<html><body><nav><a>Пункт меню</a><div>{body}</div></body></html>")
        self.assertEqual(text.count("Абзац номер"), 20)
        self.assertIn("Пункт меню", text)  # незакрытый <nav> вынуждает оставить и меню

    def test_snippets(self):
        self.assertEqual(html_to_text(" A <b>bold</b> &amp; <script>hide()</script>text "), "A bold & text")
        self.assertEqual(html_to_text("П affix … "), "П affix …")


class WebSearchToolTest(unittest.TestCase):
    def search(self, tool, **arguments):
        return execute([tool], "web_search", query="python unittest", **arguments)

    def test_first_working_source_wins_and_is_remembered(self):
        fetch, calls = scripted(reply("<html>anomaly</html>", status=202),  # lite показал капчу
                                reply("", status=403),  # html отказал
                                reply(BING_RSS, "text/xml"), reply(BING_RSS, "text/xml"))
        tool = WebSearchTool(fetch)
        first = self.search(tool, limit=2)
        self.assertEqual((first["source"], [item["url"] for item in first["results"]]),
                         ("bing", ["https://www.python.org/", "https://www.python.org/downloads/?x=1"]))
        self.assertEqual(self.search(tool)["source"], "bing")
        self.assertEqual([urlsplit(url).hostname for _, url, _ in calls],
                         ["lite.duckduckgo.com", "html.duckduckgo.com", "www.bing.com", "www.bing.com"])

    def test_wikipedia_is_the_last_resort_and_says_so(self):
        blocked = reply("<html>anomaly</html>", status=202)
        fetch, _ = scripted(blocked, blocked, http.HttpError(503, "down", "https://www.bing.com"),
                            reply(json.dumps(WIKI), "application/json"))
        found = self.search(WebSearchTool(fetch))
        self.assertEqual(found["source"], "wikipedia")
        self.assertIn("Only encyclopedia articles", found["note"])

    def test_nothing_answers(self):
        fetch, _ = scripted(*[http.HttpError(503, "down", "https://x")] * 4)
        with self.assertRaisesRegex(ToolError, "unavailable.*duckduckgo.*bing.*wikipedia"):
            WebSearchTool(fetch).execute("python")

    def test_validation_and_result_format(self):
        tool = WebSearchTool(scripted(reply(DDG_LITE))[0])
        found = execute([tool], "web_search", query="  python unittest ", limit=1)
        self.assertEqual((found["query"], found["source"], len(found["results"])), ("python unittest", "duckduckgo", 1))
        self.assertEqual(set(found["results"][0]), {"title", "url", "snippet"})
        for arguments in ({"query": "   "}, {"query": "x" * 501}, {"query": "x", "limit": 0},
                          {"query": "x", "limit": True}, {"query": "x", "limit": "3"}):
            with self.subTest(arguments=arguments):
                self.assertIn("Error:", execute([tool], "web_search", **arguments))
        self.assertIn("Today is", ToolRegistry([tool]).schemas()[0]["function"]["description"])


class FetchUrlToolTest(unittest.TestCase):
    def fetch(self, tool, url="https://example.com/page", **arguments):
        return execute([tool], "fetch_url", url=url, **arguments)

    def test_downloads_public_pages_and_truncates(self):
        fetch, calls = scripted(reply(PAGE, url="https://example.com/page"), reply("Абзац текста. " * 200))
        tool = FetchUrlTool(fetch)
        self.assertEqual(self.fetch(tool, max_chars=1000), {
            "url": "https://example.com/page", "title": "Документация & справка",
            "text": "Заголовок\n\nПервый абзац с текстом.\n\nпункт один\n\nпункт два"})
        self.assertEqual((calls[0][0], calls[0][2]["public_only"]), ("GET", True))
        long = self.fetch(tool, "https://example.com/long", max_chars=200)
        self.assertEqual(len(long["text"]), 200 + len("\n... [truncated, 2599 more characters]"))
        self.assertTrue(long["text"].endswith("\n... [truncated, 2599 more characters]"))

    def test_cache_plain_text_and_refusals(self):
        text = "Строка текста. " * 100
        fetch, calls = scripted(reply(text, "text/plain; charset=utf-8"), reply(b"%PDF-1.7", "application/pdf"),
                                http.HttpError(404, "Not Found", "https://example.com/missing"))
        tool = FetchUrlTool(fetch)
        self.assertEqual((self.fetch(tool)["title"], self.fetch(tool)["text"]), ("", text))
        self.assertEqual(len(calls), 1)  # второй раз страница взята из кэша
        with self.assertRaisesRegex(ToolError, "PDF"):
            tool.execute("https://example.com/file.pdf")
        self.assertIn("HTTP 404", self.fetch(tool, "https://example.com/missing"))
        for url, options in (("ftp://example.com/x", {}), ("example.com", {}),
                             ("https://example.com/x", {"max_chars": 10}), ("https://example.com/x", {"max_chars": True})):
            with self.subTest(url=url, options=options):
                self.assertIn("Error:", self.fetch(tool, url, **options))


class CommandLineTest(unittest.TestCase):
    def test_search_and_errors_are_printed(self):
        found = {"source": "bing", "results": [{"title": "T", "url": "https://x", "snippet": "S"}]}
        with patch("skills.web_search.WebSearchTool") as tool, redirect_stdout(io.StringIO()) as out:
            tool.return_value.execute.return_value = found
            main(["search", "q", "--limit", "3"])
            tool.return_value.execute.assert_called_once_with("q", 3)
        self.assertIn("Источник: bing\n\n1. T\n   https://x\n   S", out.getvalue())
        with patch("skills.web_search.WebSearchTool", side_effect=ToolError("down")), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                cli.run(main, ["search", "q"])
        self.assertEqual(str(stop.exception), "Error: down")
