"""Реестр инструментов и выполнение tool calls."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from typing import Any, Iterable

from core.tools.base import StructuredToolError, Tool, ToolError

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = (), max_result_chars: int = 40_000) -> None:
        self._tools: dict[str, Tool] = {}
        self.max_result_chars = max_result_chars
        for tool in tools:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if not _NAME_RE.match(tool.name):
            raise ValueError(f"Недопустимое имя инструмента: {tool.name!r}")
        if tool.name in self._tools:
            raise ValueError(f"Инструмент уже зарегистрирован: {tool.name}")
        self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self._tools.values()]

    async def execute(self, name: str, arguments: str | dict[str, Any] | None) -> str:
        """Выполнить инструмент.

        Всегда возвращает строку: ошибки не пробрасываются, а уходят модели,
        чтобы она могла исправиться на следующем шаге.
        """
        tool = self._tools.get(name)
        if tool is None:
            return f"Error: unknown tool '{name}'. Available: {', '.join(self._tools)}"
        try:
            kwargs = self._parse_arguments(arguments)
            self._validate(tool, kwargs)
            if inspect.iscoroutinefunction(tool.execute):
                result = await tool.execute(**kwargs)
            else:
                result = await asyncio.to_thread(tool.execute, **kwargs)
        except StructuredToolError as exc:
            return str(exc)
        except ToolError as exc:
            return f"Error: {exc}"
        except Exception as exc:  # инструмент не должен ронять цикл агента
            logger.exception("Tool %s failed", name)
            return f"Error: {type(exc).__name__}: {exc}"
        if not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False, default=str)
        return self._truncate(result)

    @staticmethod
    def _parse_arguments(arguments: str | dict[str, Any] | None) -> dict[str, Any]:
        if arguments is None or arguments == "":
            return {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                raise ToolError(f"arguments are not valid JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise ToolError("arguments must be a JSON object")
        return arguments

    @staticmethod
    def _validate(tool: Tool, kwargs: dict[str, Any]) -> None:
        """Проверка верхнего уровня схемы: обязательные, лишние и типы."""
        properties = tool.parameters.get("properties", {})
        missing = [key for key in tool.parameters.get("required", []) if key not in kwargs]
        if missing:
            raise ToolError(f"missing required arguments: {', '.join(missing)}")
        if tool.parameters.get("additionalProperties") is False:
            unknown = [key for key in kwargs if key not in properties]
            if unknown:
                raise ToolError(f"unknown arguments: {', '.join(unknown)}")
        for key, value in kwargs.items():
            expected = properties.get(key, {}).get("type")
            if not isinstance(expected, str) or expected not in _JSON_TYPES:
                continue
            # bool — подкласс int, поэтому проверяется отдельно
            bool_as_number = isinstance(value, bool) and expected != "boolean"
            if bool_as_number or not isinstance(value, _JSON_TYPES[expected]):
                raise ToolError(f"argument '{key}' must be of type {expected}")

    def _truncate(self, text: str) -> str:
        if len(text) <= self.max_result_chars:
            return text
        omitted = len(text) - self.max_result_chars
        return f"{text[: self.max_result_chars]}\n... [truncated {omitted} characters]"
