"""Базовый класс инструмента."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar


class ToolError(Exception):
    """Ожидаемая ошибка инструмента. Её текст возвращается модели."""


class StructuredToolError(ToolError):
    """Ошибка, текст которой — готовый JSON: модель получает его без префикса."""


class Tool(ABC):
    """Инструмент, доступный модели через tool calling.

    Наследник задаёт `name`, `description`, `parameters` (JSON Schema объекта)
    и реализует `execute`. `execute` может быть обычным методом (тогда он
    выполняется в отдельном потоке) или `async def`.
    """

    name: ClassVar[str]
    description: ClassVar[str]
    parameters: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    @abstractmethod
    def execute(self, **kwargs: Any) -> Any:
        """Выполнить инструмент и вернуть результат (строка или JSON-совместимое значение)."""

    def schema(self) -> dict[str, Any]:
        """Описание инструмента в формате OpenAI `tools`."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
