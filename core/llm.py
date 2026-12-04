"""Клиент LLM-шлюза (OpenAI-совместимый /chat/completions).

Все вызовы моделей идут только через шлюз (infra/gateway). Ключи провайдеров
core не знает: только адрес шлюза и, если нужно, ключ доступа к нему.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]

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

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMResponse:
        payload: dict[str, Any] = {"model": self.config.model, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        attempt = 0
        while True:
            try:
                raw = await asyncio.to_thread(self._post, body)
                return parse_response(raw)
            except urllib.error.HTTPError as exc:
                with exc:
                    detail = exc.read().decode("utf-8", "replace")[:1000]
                overflow = exc.code in (400, 413) and any(
                    marker in detail.lower() for marker in _OVERFLOW_MARKERS
                )
                kind = ContextOverflowError if overflow else LLMError
                error = kind(f"gateway returned HTTP {exc.code}: {detail}")
                retryable = exc.code in RETRY_STATUSES
            except ValueError as exc:  # например, URL без схемы
                raise LLMError(f"invalid gateway settings: {exc}") from exc
            except (OSError, http.client.HTTPException) as exc:  # сеть и таймауты
                error = LLMError(f"gateway is unreachable at {self.config.base_url}: {exc}")
                retryable = True
            if not retryable or attempt >= self.config.max_retries:
                raise error
            await asyncio.sleep(2**attempt)
            attempt += 1

    def _post(self, body: bytes) -> bytes:
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        request = urllib.request.Request(
            f"{self.config.base_url.rstrip('/')}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.config.timeout) as response:
            return response.read()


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
