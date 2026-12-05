"""HTTP-помощник для скиллов: стандартная библиотека, лимит размера ответа,
запрет приватных адресов для URL, которые присылает модель."""

from __future__ import annotations

import email.message
import http.client
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from core.tools.base import ToolError

MAX_BODY_BYTES = 2_000_000
DEFAULT_TIMEOUT = 20
ALLOWED_PORTS = {80, 443}
# Описательный User-Agent требуют GitHub и Wikimedia
USER_AGENT = "AiAgentPersonalAssistant/0.1 (https://github.com/sivkaburka47/AiAgent)"
_LOCAL_HOSTNAMES = ("localhost", ".local", ".internal", ".home.arpa")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([a-z0-9_.:-]+)""", re.IGNORECASE)


class HttpError(ToolError):
    """Сервер ответил с ошибкой 4xx/5xx."""

    def __init__(self, status: int, body: str, url: str, headers: email.message.Message | None = None) -> None:
        self.status = status
        self.body = body
        self.headers = headers  # заголовки ответа, если известны
        super().__init__(f"HTTP {status} from {url}: {body[:300]}")


@dataclass
class HttpResponse:
    status: int
    headers: email.message.Message  # имена заголовков нечувствительны к регистру
    body: bytes
    url: str = ""  # итоговый адрес после перенаправлений

    def text(self) -> str:
        return decode_text(self.body, self.headers.get("Content-Type", ""))

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ToolError(f"invalid JSON from {self.url}: {exc}") from exc


def check_public_url(url: str) -> None:
    """URL, который можно открывать по просьбе модели: только http(s) на публичный адрес."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme not in ("http", "https") or not host:
        raise ToolError(f"only http(s) URLs are supported: {url!r}")
    if port is not None and port not in ALLOWED_PORTS:
        raise ToolError(f"port {port} is not allowed: {url!r}")
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(_LOCAL_HOSTNAMES):
        raise ToolError("refusing to open a local address")
    try:
        infos = socket.getaddrinfo(
            host, port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP
        )
    except OSError as exc:
        raise ToolError(f"cannot resolve {host}: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ToolError(f"refusing to open a private address: {host} resolves to {ip}")


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | dict | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_BODY_BYTES,
    public_only: bool = False,
) -> HttpResponse:
    """Выполнить запрос и вернуть не больше max_bytes тела ответа.

    Сетевые ошибки и статусы 4xx/5xx превращаются в ToolError — модель их увидит.
    `public_only` запрещает локальные и приватные адреса, в том числе после перенаправления.
    """
    if public_only:
        check_public_url(url)
    data = None
    extra = {}
    if isinstance(body, (dict, list)):
        data, extra = json.dumps(body, ensure_ascii=False).encode("utf-8"), {
            "Content-Type": "application/json"
        }
    elif isinstance(body, str):
        data = body.encode("utf-8")
    elif body is not None:
        data = body
    if method.upper() not in ("GET", "HEAD", "OPTIONS", "TRACE") and data is not None and "Content-Type" not in (headers or {}):
        extra.setdefault("Content-Type", "application/x-www-form-urlencoded")
    merged = {"User-Agent": USER_AGENT, **extra, **(headers or {})}
    target = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
    http_request = urllib.request.Request(target, data=data, headers=merged, method=method.upper())
    handler = _PublicRedirectHandler() if public_only else urllib.request.HTTPRedirectHandler()
    try:
        with urllib.request.build_opener(handler).open(http_request, timeout=timeout) as response:
            return HttpResponse(
                response.status, response.headers, response.read(max_bytes), response.geturl()
            )
    except urllib.error.HTTPError as exc:
        with exc:
            detail = exc.read(1000).decode("utf-8", "replace")
        raise HttpError(exc.code, detail, url, exc.headers) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        raise ToolError(f"request to {url} failed: {getattr(exc, 'reason', exc)}") from exc


def get_json(url: str, params: dict | None = None, headers: dict[str, str] | None = None, **kwargs: Any) -> Any:
    return request(
        "GET", with_query(url, params), headers={"Accept": "application/json", **(headers or {})}, **kwargs
    ).json()


def with_query(url: str, params: dict | None) -> str:
    """Добавить параметры к URL, не трогая уже имеющиеся."""
    if not params:
        return url
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
    return f"{url}{'&' if urllib.parse.urlsplit(url).query else '?'}{query}"


def decode_text(data: bytes, content_type: str = "") -> str:
    """Текст из тела ответа: charset из заголовка, затем из <meta>, затем перебор типичных."""
    charset = None
    if content_type:
        charset = email.message.Message([f"Content-Type: {content_type}"]).get_param("charset")
    if not charset:
        match = _META_CHARSET.search(data[:4096])
        charset = match.group(1).decode("ascii", "replace") if match else None
    for encoding in (charset, "utf-8", "cp1251"):
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")
