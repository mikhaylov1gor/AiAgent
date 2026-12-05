# AGENTS.md

Инструкция для ИИ-агентов, работающих с этим репозиторием (изменяющих код).
Правила для самого ассистента, которого видит пользователь, — в `core/prompts/AGENTS.md`.

## Карта модулей

- `core/` — ядро агента: цикл (`agent_loop.py`), инструменты (`tools/base.py` — базовый
  `Tool`, `tools/registry.py` — реестр, `tools/fs.py` — файлы), навыки (`skills.py` +
  `prompts/skills/*/SKILL.md`), уплотнение контекста (`compaction.py`), клиент шлюза (`llm.py`).
- `memory/` — факты, сессии, очередь задач; хранение в SQLite через `shared/db.py`.
- `interfaces/` — точка сборки агента `agent.py::build_agent` (сюда добавляются новые
  инструменты), сервис `service.py`, CLI и Telegram-бот.
- `infra/` — docker-compose, шлюз LiteLLM (`gateway/`), песочница shell (`sandbox/`).
- `skills/` — скиллы агента; сборка `__init__.py::create_skill_tools`; детали в `skills/README.md`.
- `shared/` — `config.py` (настройки из окружения и `.env`), `db.py` (SQLite).

## Команды

```sh
# тесты (без сети, сервера не нужны)
python -m unittest discover -s core/tests -t .
python -m unittest discover -s interfaces/tests -t .
python -m unittest infra.sandbox.test_permissions
python -m unittest discover -s skills/tests -t .

# инфраструктура
docker compose build sandbox
docker compose --env-file .env -f docker-compose.yml -f infra/gateway/reseller.compose.yaml up -d gateway
python -m infra.smoke            # сквозная проверка, ПЛАТНЫЕ запросы

# ручные проверки скиллов без модели — см. skills/README.md
python -m skills.web_search search "запрос"
```

## Соглашения

- **Стандартная библиотека** в `core/`, `skills/`, `memory/`, `interfaces/`, `shared/`.
  Внешние пакеты допустимы только там, где они уже есть: LiteLLM в контейнере шлюза,
  `aiogram` в Telegram-боте.
- **Секреты** — только в `.env` (в `.gitignore`); образец переменных — `.env.example`.
  Не коммитьте ключи и не вставляйте их в код, тесты или документацию.
- **Новый инструмент**: наследник `core.tools.base.Tool` (`name`, `description`,
  `parameters` — JSON Schema, `execute`); ошибки — `ToolError` (готовый JSON —
  `StructuredToolError`); реестр превращает их в строку `Error: ...`, а не в исключение.
  Регистрация: shell и файлы с разрешениями — в `build_agent` (через
  `AccessController`/`ShellExecutor`, см. `core/permissions.py`), скиллы — через
  `create_skill_tools`. Сетевые вызовы тестируйте подменой транспорта
  (см. `skills/tests/support.py`).
- **Новый скилл**: модуль в `skills/`, инструменты через `create_skill_tools`,
  инструкция для модели — `core/prompts/skills/<имя>/SKILL.md`, раздел в
  `skills/README.md`, CLI-запуск `python -m skills.<модуль>` для проверки без модели.
- **Тесты** не зависят от сети, времени реального мира (подменяйте часы) и чужих
  каталогов; временные файлы — через `tempfile`. Падение `core.tests.test_tools.
  test_cannot_escape_workspace` на Windows без Developer Mode — ограничение
  `os.symlink`, не регрессия.
- **База**: любое новое хранилище — таблица в общей SQLite (`Database.transaction`),
  схема создаётся `executescript` при первом обращении, время — UTC.
- Комментарии и докстринги в этом репозитории по команде пишут по-русски.
