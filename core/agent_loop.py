"""Нативный agent loop: messages → LLM → tool_calls → execute → append → repeat."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from core.compaction import SUMMARY_PREFIX, CompactionResult, Compactor
from core.llm import ContextOverflowError, LLMClient, LLMError, LLMResponse, Message
from core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass
class ToolEvent:
    """Уведомление интерфейсу о вызове инструмента."""

    name: str
    arguments: str
    result: str | None = None  # None — инструмент ещё выполняется


@dataclass
class ContextUsage:
    """Оценка заполнения контекстного окна, в токенах."""

    total: int  # весь следующий запрос без новой реплики
    base: int  # из них системный промпт и описания инструментов
    limit: int  # окно модели
    trigger: int  # после этого объёма включается автосжатие
    messages: int
    summarized: bool  # начало истории уже заменено сводкой


EventHandler = Callable[[ToolEvent], None]
CompactionHandler = Callable[[CompactionResult], None]


class Agent:
    """Один диалог. Экземпляр не рассчитан на параллельные вызовы `run`."""

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRegistry,
        system_prompt: str = "",
        max_iterations: int = 20,
        on_event: EventHandler | None = None,
        compactor: Compactor | None = None,
        on_compaction: CompactionHandler | None = None,
    ) -> None:
        if max_iterations < 1:
            raise ValueError("max_iterations must be positive")
        self.llm = llm
        self.tools = tools
        self.system_prompt = system_prompt
        self.max_iterations = max_iterations
        self.on_event = on_event
        self.compactor = compactor
        self.on_compaction = on_compaction
        # вызывается с True перед автосжатием и с False после него
        self.on_compacting: Callable[[bool], None] | None = None
        self.history: list[Message] = []  # без системного промпта

    def reset(self) -> None:
        self.history.clear()

    async def run(self, user_input: str) -> str:
        """Обработать реплику пользователя и вернуть финальный ответ ассистента.

        Ошибки LLM (`LLMError`) пробрасываются вызывающему. История при этом
        остаётся корректной: на каждый tool_call есть ответ.
        """
        request: Message = {"role": "user", "content": user_input}
        self.history.append(request)
        try:
            return await self._loop()
        except BaseException:
            if self.history and self.history[-1] is request:  # модель не успела ответить
                self.history.pop()
            raise

    async def _loop(self) -> str:
        for _ in range(self.max_iterations):
            response = await self._complete()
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

    def context_usage(self) -> ContextUsage | None:
        """Оценка по длине текста. None, если compaction не подключён."""
        if self.compactor is None:
            return None
        schemas = self.tools.schemas() or None
        system = [{"role": "system", "content": self.system_prompt}] if self.system_prompt else []
        config = self.compactor.config
        first = self.history[0].get("content") if self.history else None
        return ContextUsage(
            total=self.compactor.estimate(self._messages(), schemas),
            base=self.compactor.estimate(system, schemas),
            limit=config.context_tokens,
            trigger=int(config.context_tokens * config.threshold),
            messages=len(self.history),
            summarized=isinstance(first, str) and first.startswith(SUMMARY_PREFIX),
        )

    async def compact(self) -> CompactionResult | None:
        """Принудительно сжать историю."""
        if self.compactor is None:
            return None
        result = await self.compactor.compact(self.history, force=True)
        if result:
            self._apply(result)
        return result

    async def _complete(self) -> LLMResponse:
        """Запрос к модели с compaction до него или после переполнения контекста."""
        schemas = self.tools.schemas() or None
        if self.compactor and self.compactor.needs_compaction(self._messages(), schemas):
            try:
                result = await self._auto_compact()
            except LLMError as exc:  # пробуем без сжатия: оценка могла быть завышена
                logger.warning("Compaction failed: %s", exc)
            else:
                if result:
                    self._apply(result)

        messages = self._messages()
        try:
            response = await self.llm.complete(messages, schemas)
        except ContextOverflowError as overflow:
            if self.compactor is None:
                raise
            try:
                result = await self._auto_compact(force=True)
            except LLMError as exc:
                logger.warning("Compaction failed: %s", exc)
                raise overflow
            if result is None:
                raise
            self._apply(result)
            messages = self._messages()
            response = await self.llm.complete(messages, schemas)
        if self.compactor:
            self.compactor.calibrate(messages, schemas, response.usage)
        return response

    async def _auto_compact(self, force: bool = False) -> CompactionResult | None:
        if self.on_compacting:
            self.on_compacting(True)
        try:
            return await self.compactor.compact(self.history, force=force)
        finally:
            if self.on_compacting:
                self.on_compacting(False)

    def _apply(self, result: CompactionResult) -> None:
        self.history[:] = result.history
        if self.on_compaction:
            self.on_compaction(result)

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
