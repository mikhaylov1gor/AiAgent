"""Заглушки для тестов скиллов: транспорт по сценарию и запуск инструмента через реестр."""

import asyncio
import email.message
import json
from urllib.parse import parse_qs, urlsplit

from core.tools import ToolRegistry
from core.tools.base import Tool, ToolError
from skills import http


def reply(body, content_type="text/html; charset=utf-8", status=200, url="", headers=None):
    """Готовый HttpResponse; тело может быть строкой или байтами."""
    message = email.message.Message()
    message["Content-Type"] = content_type
    for key, value in (headers or {}).items():
        message[key] = value
    return http.HttpResponse(status, message, body if isinstance(body, bytes) else body.encode("utf-8"), url)


def json_reply(data, status=200, headers=None):
    return reply(json.dumps(data), "application/json", status, headers=headers)


def scripted(*responses):
    """Транспорт, отвечающий по сценарию; исключение в сценарии поднимается как есть."""
    calls, pending = [], list(responses)

    def fetch(method, url, **options):
        calls.append((method, url, options))
        response = pending.pop(0) if pending else ToolError("no more scripted responses")
        if isinstance(response, Exception):
            raise response
        return response

    return fetch, calls


def api(*routes):
    """Транспорт с ответами по методу и пути; параметры запроса записываются в calls."""
    calls = []
    table = {(method, path): response for method, path, response in routes}

    def fetch(method, url, headers=None, body=None, **options):
        parts = urlsplit(url)
        query = {key: values[0] if len(values) == 1 else values for key, values in parse_qs(parts.query).items()}
        calls.append((method, parts.path, query, headers, body))
        if (method, parts.path) not in table:
            raise ToolError(f"unexpected request {method} {parts.path}")
        response = table[(method, parts.path)]
        if isinstance(response, Exception):
            raise response
        return response

    return fetch, calls


def execute(tools, tool_name=None, **arguments):
    """Выполнить инструмент через реестр: JSON разбирается, текст ошибки остаётся строкой.

    Первым аргументом — инструмент или список инструментов; для одиночного имя берётся из него.
    Имя именно tool_name, чтобы не путаться с аргументами самого инструмента.
    """
    if isinstance(tools, Tool):
        tools, tool_name = [tools], tools.name
    output = asyncio.run(ToolRegistry(tools).execute(tool_name, arguments))
    return json.loads(output) if output.startswith(("{", "[")) else output
