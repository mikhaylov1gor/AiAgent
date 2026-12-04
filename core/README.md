# core

Ядро ассистента. Зависимостей вне стандартной библиотеки нет, нужен Python 3.9+.

## Запуск (из корня репозитория)

```bash
python3 -m core.cli --offline
```

```bash
LLM_GATEWAY_URL=http://localhost:4000/v1 LLM_MODEL=<модель> python3 -m core.cli --workspace .
```

## Тесты

```bash
python3 -m unittest discover -s core/tests -t .
```

## Настройки шлюза

| Переменная | По умолчанию |
|---|---|
| `LLM_GATEWAY_URL` | `http://localhost:4000/v1` |
| `LLM_MODEL` | `default` |
| `LLM_GATEWAY_API_KEY` | не задан |
| `LLM_TIMEOUT` | `120` (секунды) |

Шлюз (`infra/gateway`) должен отдавать OpenAI-совместимый `POST /chat/completions`
с поддержкой `tools`. Стриминг пока не используется.

## Подключение из других модулей

```python
from core.agent_loop import Agent
from core.llm import GatewayClient
from core.prompts import load_system_prompt
from core.tools import ToolRegistry, Workspace, create_fs_tools

agent = Agent(GatewayClient(), ToolRegistry(create_fs_tools(Workspace("."))), load_system_prompt())
answer = await agent.run("Что лежит в проекте?")
```

Новый инструмент — наследник `core.tools.Tool` с `name`, `description`, `parameters`
и методом `execute` (обычным или `async`), зарегистрированный через `ToolRegistry.register`.
