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
| `LLM_CONTEXT_TOKENS` | `128000` (окно модели, нужно для compaction) |

Шлюз (`infra/gateway`) должен отдавать OpenAI-совместимый `POST /chat/completions`
с поддержкой `tools`. Стриминг пока не используется.

## Навыки (SKILL.md)

Навык — папка с файлом `SKILL.md` в `core/prompts/skills/` (или в папке из `--skills`):

```markdown
---
name: my-skill
description: Что делает навык и когда его использовать.
---

Инструкции для модели.
```

В системный промпт идут только имя и описание, остальное модель читает через `read_skill`.

## Compaction

Когда оценка запроса превышает 75% окна, старая часть истории заменяется сводкой
от той же модели. То же происходит, если шлюз вернул ошибку переполнения контекста
(HTTP 400/413). Вручную — команда `/compact` в CLI. В офлайн-режиме отключено.

## Подключение из других модулей

```python
from core.agent_loop import Agent
from core.compaction import CompactionConfig, Compactor
from core.llm import GatewayClient
from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary
from core.tools import ToolRegistry, Workspace, create_fs_tools

llm = GatewayClient()
skills = SkillLibrary([SKILLS_DIR])
tools = ToolRegistry([*create_fs_tools(Workspace(".")), ReadSkillTool(skills)])
agent = Agent(llm, tools, load_system_prompt(skills),
              compactor=Compactor(llm, CompactionConfig.from_env()))
answer = await agent.run("Что лежит в проекте?")
```

Новый инструмент — наследник `core.tools.Tool` с `name`, `description`, `parameters`
и методом `execute` (обычным или `async`), зарегистрированный через `ToolRegistry.register`.
