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
с поддержкой `tools`. Если задан `GatewayClient.on_delta`, ответ запрашивается потоком (SSE),
а рассуждения (`reasoning_content` или `reasoning`) и текст передаются по мере генерации.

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

## Разрешения на папки

Файловые инструменты из `core/tools/guarded.py` работают в workspace без вопросов.
Для абсолютного пути вне него решение принимает человек через `ApprovalUI`
(`core/permissions.py`); приглашения CLI — в `interfaces/cli/approval.py`.

- Задача — одна реплика из очереди. Разрешения хранятся только в памяти и истекают с ней.
- Чтение и запись выдаются отдельно. `edit_file` требует обоих: поиск по тексту — тоже чтение.
- Спрашивается каталог операции. Если пользователь назвал в сообщении вышележащую папку,
  спрашивается она. Корень диска не выдаётся.
- Отказ запоминается до конца задачи и приходит модели как JSON `permission_denied`.
- `.env*`, `.git`, база памяти и workspace других владельцев недоступны даже с согласия.
- Удаляющих инструментов нет. Запись означает только создание и изменение файлов.
- Это защита от действий модели, а не изоляция от других процессов на хосте.

### Контракт shell с Infra

Исполнитель реализует `execute(request)` (обычный или `async`) и получает
`core.permissions.ShellRequest`. В `interfaces/agent.py` подключён
`infra.sandbox.executor.run_approved`:

| Поле | Значение |
|---|---|
| `host_dir` | канонический каталог хоста, монтируется как `/workspace` |
| `mode` | `ro` или `rw` |
| `shell` | `bash` или `pwsh` |
| `command` | текст команды без изменений |
| `timeout` | 1–120 секунд |

Адаптеру нужен Docker на Windows или нативном Linux; на macOS он отклоняет запуск.
`infra.sandbox.tool.ShellTool` регистрировать в агенте нельзя: он запускает команды без
подтверждения.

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
