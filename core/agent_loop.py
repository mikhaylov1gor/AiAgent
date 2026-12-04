"""Нативный agent loop: messages → LLM → tool_calls → execute → append → repeat."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from core.llm import LLMClient, Message
from core.tools.registry import ToolRegistry


@dataclass
class ToolEvent:
    """Уведомление интерфейсу о вызове инструмента."""

    name: str
    arguments: str
    result: str | None = None  # None — инструмент ещё выполняется


EventHandler = Callable[[ToolEvent], None]


class Agent:
    """Один диалог. Экземпляр не рассчитан на параллельные вызовы `run`."""

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRegistry,
        system_prompt: str = "",
        max_iterations: int = 20,
        on_event: EventHandler | None = None,
    ) -> None:
        if max_iterations < 1:
            raise ValueError("max_iterations must be positive")
        self.llm = llm
        self.tools = tools
        self.system_prompt = system_prompt
        self.max_iterations = max_iterations
        self.on_event = on_event
        self.history: list[Message] = []  # без системного промпта

    def reset(self) -> None:
        self.history.clear()

    async def run(self, user_input: str) -> str:
        """Обработать реплику пользователя и вернуть финальный ответ ассистента.

        Ошибки LLM (`LLMError`) пробрасываются вызывающему. История при этом
        остаётся корректной: на каждый tool_call есть ответ.
        """
        self.history.append({"role": "user", "content": user_input})
        start = len(self.history)
        try:
            return await self._loop()
        except BaseException:
            if len(self.history) == start:  # модель не успела ответить
                self.history.pop()
            raise

    async def _loop(self) -> str:
        for _ in range(self.max_iterations):
            response = await self.llm.complete(self._messages(), self.tools.schemas() or None)
            message = response.message
            calls = message.get("tool_calls")
            if not calls:
                text = message.get("content") or ""
                self.history.append({"role": "assistant", "content": text})
                return text
            self.history.append(message)
            await self._execute_calls(calls)

        text = f"Остановлено: достигнут лимит в {self.max_iterations} шагов."
        self.history.append({"role": "assistant", "content": text})
        return text

    async def _execute_calls(self, calls: list[dict[str, Any]]) -> None:
        """Выполняет вызовы по порядку и дописывает ответы `role=tool`."""
        answered = 0
        try:
            for call in calls:
                name = call["function"]["name"]
                arguments = call["function"]["arguments"]
                self._emit(ToolEvent(name, arguments))
                result = await self.tools.execute(name, arguments)
                self.history.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": result}
                )
                answered += 1
                self._emit(ToolEvent(name, arguments, result))
        finally:
            # При отмене (Ctrl+C) API всё равно требует ответ на каждый tool_call
            for call in calls[answered:]:
                self.history.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": "Error: execution was interrupted",
                    }
                )

    def _messages(self) -> list[Message]:
        if not self.system_prompt:
            return list(self.history)
        return [{"role": "system", "content": self.system_prompt}, *self.history]

    def _emit(self, event: ToolEvent) -> None:
        if self.on_event:
            self.on_event(event)
