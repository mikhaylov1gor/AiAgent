"""Клиент LLM-шлюза (OpenAI-совместимый /chat/completions).

Все вызовы моделей идут только через шлюз (infra/gateway). Ключи провайдеров
core не знает: только адрес шлюза и, если нужно, ключ доступа к нему.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

Message = dict[str, Any]
# (вид: "reasoning" или "content", очередной фрагмент)
DeltaHandler = Callable[[str, str], None]

DEFAULT_GATEWAY_URL = "http://localhost:4000/v1"
DEFAULT_MODEL = "default"
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


class LLMError(Exception):
    """Шлюз недоступен или вернул некорректный ответ."""


class ContextOverflowError(LLMError):
    """Запрос не помещается в контекстное окно модели."""


_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "context length",
    "context window",
    "prompt is too long",
)


@dataclass
class LLMResponse:
    message: Message  # сообщение ассистента в формате OpenAI
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


class LLMClient(Protocol):
    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMResponse: ...


@dataclass
class GatewayConfig:
    base_url: str = DEFAULT_GATEWAY_URL
    model: str = DEFAULT_MODEL
    api_key: str | None = field(default=None, repr=False)
    timeout: float = 120.0
    max_retries: int = 2

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        return cls(
            base_url=os.getenv("LLM_GATEWAY_URL") or DEFAULT_GATEWAY_URL,
            model=os.getenv("LLM_MODEL") or DEFAULT_MODEL,
            api_key=os.getenv("LLM_GATEWAY_API_KEY") or None,
            timeout=float(os.getenv("LLM_TIMEOUT") or 120),
        )


class GatewayClient:
    def __init__(self, config: GatewayConfig | None = None) -> None:
        self.config = config or GatewayConfig.from_env()
        # Если задан, ответ запрашивается потоком, а фрагменты приходят сюда по мере
        # генерации (в потоке event loop). Рассуждения в историю диалога не попадают.
        self.on_delta: Optional[DeltaHandler] = None

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMResponse:
        payload: dict[str, Any] = {"model": self.config.model, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        handler = self.on_delta
        streaming = handler is not None

        attempt = 0
        while True:
            body = _encode(payload, streaming)
            received = False
            try:
                if not streaming:
                    return parse_response(await asyncio.to_thread(self._post, body))
                loop = asyncio.get_running_loop()
                stop = threading.Event()

                def emit(kind: str, text: str) -> None:
                    nonlocal received
                    received = True
                    loop.call_soon_threadsafe(handler, kind, text)

                try:
                    return parse_response(
                        await asyncio.to_thread(self._post_stream, body, emit, stop)
                    )
                finally:
                    stop.set()  # при отмене поток чтения должен остановиться
            except urllib.error.HTTPError as exc:
                with exc:
                    detail = exc.read().decode("utf-8", "replace")[:1000]
                overflow = exc.code in (400, 413) and any(
                    marker in detail.lower() for marker in _OVERFLOW_MARKERS
                )
                kind = ContextOverflowError if overflow else LLMError
                if streaming and exc.code == 400 and not overflow:
                    streaming = False  # провайдер не принимает поток: обычный запрос
                    continue
                error = kind(f"gateway returned HTTP {exc.code}: {detail}")
                retryable = exc.code in RETRY_STATUSES
            except ValueError as exc:  # например, URL без схемы
                raise LLMError(f"invalid gateway settings: {exc}") from exc
            except (OSError, http.client.HTTPException) as exc:  # сеть и таймауты
                error = LLMError(f"gateway is unreachable at {self.config.base_url}: {exc}")
                retryable = True
            # после показанных фрагментов повтор задвоил бы вывод
            if received or not retryable or attempt >= self.config.max_retries:
                raise error
            await asyncio.sleep(2**attempt)
            attempt += 1

    def _post(self, body: bytes) -> bytes:
        with self._open(body) as response:
            return response.read()

    def _post_stream(self, body: bytes, emit: DeltaHandler, stop: threading.Event) -> bytes:
        with self._open(body) as response:
            if "text/event-stream" not in response.headers.get("Content-Type", ""):
                return response.read()  # шлюз ответил обычным JSON
            return assemble_stream(response, emit, stop)

    def _open(self, body: bytes) -> Any:
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        request = urllib.request.Request(
            f"{self.config.base_url.rstrip('/')}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        return urllib.request.urlopen(request, timeout=self.config.timeout)


def _encode(payload: dict[str, Any], streaming: bool) -> bytes:
    if streaming:
        payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def assemble_stream(lines: Any, emit: DeltaHandler, stop: threading.Event) -> bytes:
    """Собрать SSE-поток в обычный ответ /chat/completions."""
    content: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finish: str | None = None
    usage: dict[str, Any] = {}
    done = False
    try:
        for raw in lines:
            if stop.is_set():
                break
            line = raw.decode("utf-8").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            chunk = json.loads(data)
            if chunk.get("error"):
                detail = json.dumps(chunk["error"], ensure_ascii=False)[:1000]
                overflow = any(marker in detail.lower() for marker in _OVERFLOW_MARKERS)
                raise (ContextOverflowError if overflow else LLMError)(
                    f"gateway stream error: {detail}"
                )
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                finish = choice.get("finish_reason") or finish
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    emit("reasoning", reasoning)
                if delta.get("content"):
                    content.append(delta["content"])
                    emit("content", delta["content"])
                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part.get("index", 0), {"id": None, "name": "", "args": ""})
                    call["id"] = part.get("id") or call["id"]
                    function = part.get("function") or {}
                    call["name"] += function.get("name") or ""
                    call["args"] += function.get("arguments") or ""
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LLMError(f"unexpected gateway stream: {exc}") from exc
    if not done and finish is None:  # обрезанный ответ нельзя выполнять
        raise LLMError("gateway stream ended before the answer was complete")
    message: dict[str, Any] = {"content": "".join(content) or None}
    if calls:
        message["tool_calls"] = [
            {"id": call["id"], "function": {"name": call["name"], "arguments": call["args"]}}
            for _, call in sorted(calls.items())
        ]
    answer = {"choices": [{"message": message, "finish_reason": finish}], "usage": usage}
    return json.dumps(answer, ensure_ascii=False).encode("utf-8")


def parse_response(raw: bytes) -> LLMResponse:
    try:
        data = json.loads(raw)
        choice = data["choices"][0]
        source = choice["message"]
        message: Message = {"role": "assistant", "content": source.get("content")}
        calls = []
        for index, call in enumerate(source.get("tool_calls") or []):
            function = call["function"]
            arguments = function.get("arguments") or "{}"
            if not isinstance(arguments, str):  # некоторые провайдеры шлют объект
                arguments = json.dumps(arguments, ensure_ascii=False)
            calls.append(
                {
                    "id": call.get("id") or f"call_{data.get('id', 'local')}_{index}",
                    "type": "function",
                    "function": {"name": function["name"], "arguments": arguments},
                }
            )
        if calls:
            message["tool_calls"] = calls
        return LLMResponse(message, choice.get("finish_reason"), data.get("usage") or {})
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        preview = raw[:500].decode("utf-8", "replace")
        raise LLMError(f"unexpected gateway response: {preview}") from exc
