"""Поиск в интернете без API-ключей и чтение веб-страниц по адресу.

Источники поиска — цепочка: DuckDuckGo → Bing (RSS-выдача) → Wikipedia.
Сработавший источник запоминается и в следующий раз пробуется первым.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from core.tools.base import Tool, ToolError
from skills import cli, http

logger = logging.getLogger(__name__)

MAX_RESULTS = 10
SNIPPET_CHARS = 300
TITLE_CHARS = 120
DEFAULT_FETCH_CHARS = 6000
MAX_FETCH_CHARS = 20_000
SEARCH_TIMEOUT = 12  # секунд на один источник
CACHE_SECONDS = 600
CACHE_PAGES = 20

BING = "https://www.bing.com/search"
DUCKDUCKGO = ("https://lite.duckduckgo.com/lite/", "https://html.duckduckgo.com/html/")
CYRILLIC = re.compile(r"[А-Яа-яЁё]")
SERVICE_HOSTS = {"bing.com", "www.bing.com", "go.microsoft.com", "duckduckgo.com", "login.live.com"}
DROP_QUERY_PARAMS = {"fbclid", "gclid", "ref", "ref_src", "rut", "yclid"}
RSS_ACCEPT = {"Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.7"}
PAGE_ACCEPT = {"Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.5"}


# ---------- разметка: текст, адреса ----------


class HTMLText(HTMLParser):
    """Текст из HTML без служебных блоков; блочные теги дают перевод строки.

    Помимо текста всей страницы собирает текст внутри <main> и <article> —
    там обычно лежит содержание без меню и рекламы.
    """

    HIDDEN = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "object", "embed"})
    CHROME = HIDDEN | {"nav", "footer", "aside", "header", "form"}  # меню, подвалы и прочая обвязка
    BLOCKS = frozenset({"address", "article", "blockquote", "body", "br", "dd", "div", "dt", "figcaption",
                        "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "ol", "p", "pre",
                        "section", "table", "td", "th", "tr", "ul"})

    def __init__(self, skip=frozenset()) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = frozenset(skip)
        self.title = ""
        self._parts: list[str] = []
        self._content: list[str] = []  # то, что внутри main/article
        self._title: list[str] | None = None
        self._open: list[str] = []  # незакрытые пропускаемые теги
        self._landmarks = 0  # вложенность main/article

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self._open.append(tag)
        elif tag == "title":
            self._title = []
        elif not self._open:
            if tag in ("main", "article"):
                self._landmarks += 1
            if tag in self.BLOCKS:
                self._parts.append("\n")
                if self._landmarks:
                    self._content.append("\n")

    def handle_endtag(self, tag):
        if tag in self.skip and tag in self._open:
            del self._open[self._open.index(tag):]  # закрываются и вложенные в него
        elif tag == "title" and self._title is not None:
            self.title = " ".join("".join(self._title).split())
            self._title = None
        elif not self._open:
            if tag in ("main", "article") and self._landmarks:
                self._landmarks -= 1
            if tag in self.BLOCKS and tag not in ("br", "hr"):
                self._parts.append("\n")
                if self._landmarks:
                    self._content.append("\n")

    def handle_data(self, data):
        if self._title is not None:
            self._title.append(data)
        elif not self._open:
            self._parts.append(data)
            if self._landmarks:
                self._content.append(data)

    def text(self) -> str:
        return _plain("".join(self._parts))

    def content_text(self) -> str:
        return _plain("".join(self._content))


def _plain(text: str) -> str:
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r" *\n *", "\n", text)).strip()


def _extract(html: str, skip: frozenset[str]) -> HTMLText:
    parser = HTMLText(skip)
    parser.feed(html)
    parser.close()
    return parser


def html_to_text(fragment: str) -> str:
    """Видимый текст HTML-фрагмента в одну строку."""
    return " ".join(_extract(fragment, HTMLText.HIDDEN).text().split())


def extract_page(html: str) -> tuple[str, str]:
    """Заголовок и читаемый текст страницы.

    Предпочитается содержание из <main>/<article>. Если незакрытый тег обвязки
    «съел» почти весь текст, берётся вариант без её пропуска.
    """
    lenient = _extract(html, HTMLText.HIDDEN)
    strict = _extract(html, HTMLText.CHROME)
    content = strict.content_text()
    if content and len(content) * 5 >= len(lenient.text()):
        return strict.title, content
    parser = strict if len(strict.text()) * 2 >= len(lenient.text()) else lenient
    return parser.title, parser.text()


def normalize_url(url: str) -> str:
    """Адрес без регистра хоста, якоря и трекинговых параметров; пустая строка — не веб-адрес."""
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    params = parse_qs(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, values in params.items()
            if not key.startswith("utm_") and key not in DROP_QUERY_PARAMS for value in values]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(kept), ""))


def clean_results(items: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """Результаты поиска: только веб-адреса, без дублей, рекламы и сервисов самого поисковика."""
    results, seen = [], set()
    for item in items:
        url = normalize_url(item.get("url", ""))
        if not url or url in seen or urlsplit(url).hostname in SERVICE_HOSTS:
            continue
        seen.add(url)
        results.append({
            "title": cut(" ".join(item.get("title", "").split()), TITLE_CHARS),
            "url": url,
            "snippet": cut(" ".join(item.get("snippet", "").split()), SNIPPET_CHARS),
        })
        if len(results) == limit:
            break
    return results


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------- источники поиска ----------


def parse_rss(body: bytes) -> list[dict[str, str]]:
    """Результаты из RSS-выдачи Bing."""
    items = []
    for element in ET.fromstring(body).iter():
        if element.tag.rsplit("}", 1)[-1] != "item":
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child.text or "" for child in element}
        items.append({
            "title": html_to_text(fields.get("title", "")),
            "url": fields.get("link", "").strip(),
            "snippet": html_to_text(fields.get("description", "")),
        })
    return items


def duck_target(href: str) -> str:
    """Адрес результата из ссылки-перенаправления DuckDuckGo; пустая строка — реклама."""
    if "duckduckgo.com/l/" in href:
        href = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
    return "" if urlsplit(href).path.startswith("/y.js") else href


class _DuckParser(HTMLParser):
    """Выдача DuckDuckGo: в lite заголовок — a.result-link и td.result-snippet,
    в html — a.result__a и a.result__snippet. Реклама идёт той же разметкой,
    но с адресом вида duckduckgo.com/y.js."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._field: str | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if tag == "a" and {"result__a", "result-link"} & classes:
            url = duck_target(attributes.get("href", ""))
            if url:
                self._current = {"title": "", "url": url, "snippet": ""}
                self._field = "title"
        elif tag in ("a", "td") and {"result__snippet", "result-snippet"} & classes:
            self._field = "snippet"

    def handle_endtag(self, tag):
        if tag == "a" and self._field == "title" and self._current is not None:
            self.results.append(self._current)
            self._current, self._field = None, None
        elif tag in ("a", "td") and self._field == "snippet":
            self._field = None

    def handle_data(self, data):
        if self._field == "title" and self._current is not None:
            self._current["title"] += data
        elif self._field == "snippet" and self.results:
            self.results[-1]["snippet"] += data


def parse_duckduckgo(page: str) -> list[dict[str, str]]:
    parser = _DuckParser()
    parser.feed(page)
    parser.close()
    return parser.results


def search_bing(fetch: Callable, query: str, limit: int) -> list[dict[str, str]]:
    market = "ru-RU" if CYRILLIC.search(query) else "en-US"
    response = fetch("GET", http.with_query(BING, {"q": query, "format": "rss", "count": limit, "mkt": market}),
                     headers=RSS_ACCEPT, timeout=SEARCH_TIMEOUT)
    return parse_rss(response.body)


def search_duckduckgo(fetch: Callable, query: str, limit: int) -> list[dict[str, str]]:
    for endpoint in DUCKDUCKGO:
        response = fetch("GET", http.with_query(endpoint, {"q": query}), timeout=SEARCH_TIMEOUT,
                         headers={"Accept": "text/html"})
        if response.status == 200:
            results = parse_duckduckgo(response.text())
            if results and "bots use DuckDuckGo" not in response.text():
                return results
    return []


def search_wikipedia(fetch: Callable, query: str, limit: int) -> list[dict[str, str]]:
    language = "ru" if CYRILLIC.search(query) else "en"
    base = f"https://{language}.wikipedia.org"
    params = {"action": "query", "list": "search", "srsearch": query, "srlimit": limit,
              "format": "json", "utf8": 1}
    data = fetch("GET", http.with_query(f"{base}/w/api.php", params),
                 headers={"Accept": "application/json"}, timeout=SEARCH_TIMEOUT).json()
    return [{
        "title": item["title"],
        "url": f"{base}/wiki/{quote(item['title'].replace(' ', '_'), safe='(),')}",
        "snippet": html_to_text(item.get("snippet", "")),
    } for item in data["query"]["search"]]


BACKENDS = {"duckduckgo": search_duckduckgo, "bing": search_bing, "wikipedia": search_wikipedia}


class WebSearchTool(Tool):
    name = "web_search"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query in the language of the topic"},
            "limit": {"type": "integer",
                      "description": f"Maximum number of results, 1 to {MAX_RESULTS}, default 8"},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(self, fetch: Callable = http.request) -> None:
        self.fetch = fetch
        self.backends = dict(BACKENDS)
        self._preferred = "duckduckgo"  # источник, который ответил в прошлый раз
        self.description = (
            "Search the web; returns up to `limit` results with title, url and snippet. "
            f"Snippets are short, so read promising pages with fetch_url. Today is {date.today():%Y-%m-%d}."
        )

    def execute(self, query: str, limit: int = 8) -> dict[str, Any]:
        query = query.strip()
        if not query:
            raise ToolError("query must not be empty")
        if len(query) > 500:
            raise ToolError("query is longer than 500 characters")
        if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
            raise ToolError(f"limit must be between 1 and {MAX_RESULTS}")
        order = [self._preferred, *(name for name in self.backends if name != self._preferred)]
        failures: list[str] = []
        for name in order:
            try:
                results = clean_results(self.backends[name](self.fetch, query, limit), limit)
            except Exception as exc:  # источник недоступен или изменил формат — пробуем следующий
                logger.info("Search backend %s failed: %s", name, exc)
                failures.append(f"{name}: {exc}")
                continue
            if not results:
                failures.append(f"{name}: no results")
                continue
            self._preferred = name
            answer: dict[str, Any] = {"query": query, "source": name, "results": results}
            if name == "wikipedia":
                answer["note"] = "Only encyclopedia articles: the general search engines did not answer."
            return answer
        raise ToolError("Web search is unavailable right now. " + " | ".join(failures))


class FetchUrlTool(Tool):
    name = "fetch_url"
    description = (
        "Download a web page and return its title, final url and readable text. "
        "Use it to read a result of web_search or a link from the user."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "http(s) address of the page"},
            "max_chars": {"type": "integer",
                          "description": f"Maximum characters of text to return, default {DEFAULT_FETCH_CHARS}"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    def __init__(self, fetch: Callable = http.request, cache_seconds: int = CACHE_SECONDS) -> None:
        self.fetch = fetch
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, dict[str, str]]] = {}

    def execute(self, url: str, max_chars: int = DEFAULT_FETCH_CHARS) -> dict[str, str]:
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ToolError("only http(s) URLs are supported")
        if type(max_chars) is not int or not 200 <= max_chars <= MAX_FETCH_CHARS:
            raise ToolError(f"max_chars must be between 200 and {MAX_FETCH_CHARS}")
        cached = self._cache.get(url)
        if cached and time.monotonic() - cached[0] < self.cache_seconds:
            page = cached[1]
        else:
            page = self._download(url)
            self._cache[url] = (time.monotonic(), page)
            for stale in sorted(self._cache, key=lambda key: self._cache[key][0])[:-CACHE_PAGES]:
                del self._cache[stale]
        text = page["text"]
        if len(text) > max_chars:
            text = f"{text[:max_chars]}\n... [truncated, {len(text) - max_chars} more characters]"
        return {**page, "text": text}

    def _download(self, url: str) -> dict[str, str]:
        response = self.fetch("GET", url, public_only=True, headers=PAGE_ACCEPT)
        content_type = response.headers.get("Content-Type", "").lower()
        if "pdf" in content_type or response.body.startswith(b"%PDF-"):
            raise ToolError("PDF is not supported; look for an HTML version of the document")
        text = response.text()
        if "html" in content_type or re.search(r"<(!doctype|html|body|p|div)\b", text[:2000], re.IGNORECASE):
            title, text = extract_page(text)
        else:
            title = ""
        return {"url": response.url or url, "title": title, "text": text}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Поиск в интернете и чтение страниц")
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="найти по запросу")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=8)
    fetch = commands.add_parser("fetch", help="прочитать страницу")
    fetch.add_argument("url")
    fetch.add_argument("--max-chars", type=int, default=DEFAULT_FETCH_CHARS)
    args = parser.parse_args(argv)
    if args.command == "search":
        found = WebSearchTool().execute(args.query, args.limit)
        print(f"Источник: {found['source']}")
        for number, item in enumerate(found["results"], 1):
            print(f"\n{number}. {item['title']}\n   {item['url']}\n   {item['snippet']}")
    else:
        page = FetchUrlTool().execute(args.url, args.max_chars)
        print(f"{page['title']}\n{page['url']}\n\n{page['text']}")


if __name__ == "__main__":
    cli.run(main)
