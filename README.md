# AiAgent

Персональный ИИ-ассистент: ядро с инструментами и окном контекста, шлюз к LLM,
песочница для shell-команд, память в SQLite, интерфейсы CLI и Telegram и набор
скиллов — поиск в интернете, GitHub, напоминания, личный календарь Google,
расписание ТГУ и умный дом Яндекса. Стандартная библиотека Python плюс Docker; из внешних пакетов
нужны только `aiogram` для Telegram-интерфейса и сам LiteLLM внутри контейнера шлюза.

## Как устроен репозиторий

| Каталог | Что внутри |
|---|---|
| `core/` | Ядро: цикл агента (`agent_loop.py`), инструменты и их реестр (`tools/`), навигационные навыки (`skills.py`, промпты в `prompts/skills/`), уплотнение истории (`compaction.py`), клиент шлюза (`llm.py`) |
| `memory/` | Долговременная память (факты с векторным поиском), история сессий, общая очередь задач CLI↔Telegram — всё в SQLite |
| `interfaces/` | Сборка агента (`agent.py`), сервис разговоров с очередью (`service.py`), CLI (`cli/main.py`), Telegram-бот (`telegram/bot.py`) |
| `infra/` | Docker: шлюз LiteLLM (`gateway/`), изолированная песочница shell (`sandbox/`), сквозная проверка (`smoke.py`), отчёт по расходу (`observability/report.py`) |
| `skills/` | Скиллы агента: поиск, GitHub, напоминания, календарь, расписание ТГУ — детали в [`skills/README.md`](skills/README.md) |
| `shared/` | Общее: конфигурация (`.env`, пути, владелец), SQLite-обёртка |

## Быстрый старт

Нужны Python 3.10+, Docker Desktop (Linux-контейнеры) и Compose v2. Команды — из корня репозитория.

```sh
# 1. Зависимости ядра не нужны, Telegram-интерфейс опционален:
pip install -r interfaces/telegram/requirements.txt   # только для бота

# 2. Настройки: скопируйте образец и впишите ключ провайдера
cp .env.example .env

# 3. Каталог песочницы и образ
mkdir -p docker-data/workspace
docker compose build sandbox

# 4. Шлюз (с reseller-файлом модель default → gpt-5.6-luna)
docker compose --env-file .env -f docker-compose.yml -f infra/gateway/reseller.compose.yaml up -d gateway

# 5. Проверка шлюза (бесплатно) и сквозной прогон (платный)
curl -s http://127.0.0.1:4000/v1/models
python -m infra.smoke

# 6. Интерфейсы
python -m interfaces.cli.main          # консольный чат (/help, /exit)
python -m interfaces.telegram.bot      # бот, нужен TELEGRAM_BOT_TOKEN
```

Шлюз слушает только `127.0.0.1:4000`; клиент ядра по умолчанию ходит на
`http://localhost:4000/v1` с именем модели `default`. После перезагрузки ПК
достаточно повторить шаг 4 (контейнеры запускаются вручную).

Подробности по инфраструктуре — [`infra/README.md`](infra/README.md), по скиллам
и их переменным — [`skills/README.md`](skills/README.md).

## Переменные окружения

Все необязательные значения можно оставить в `.env` (игнорируется Git); образец —
[`.env.example`](.env.example). Ключевые:

| Переменная | Зачем | По умолчанию |
|---|---|---|
| `PROVIDER_API_KEY` | ключ LLM-провайдера для шлюза | — |
| `GATEWAY_MODEL` | модель шлюза | `openai/gpt-4o-mini` (reseller-файл: `openai/gpt-5.6-luna`) |
| `ASSISTANT_OWNER_ID` | владелец; числовой id нужен Telegram и напоминаниям | `local` |
| `ASSISTANT_DB` | файл SQLite | `docker-data/assistant.sqlite3` |
| `TELEGRAM_BOT_TOKEN` | Telegram-интерфейс и доставка напоминаний | — |
| `GITHUB_TOKEN` | GitHub: без токена 60 запросов/час на чтение | — |
| `GITHUB_DEFAULT_REPO` | репозиторий по умолчанию github-инструментов | — |
| `TSU_GROUP_ID` | группа владельца в расписании ТГУ | — |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | OAuth-клиент календаря | — |
| `SANDBOX_WORKSPACE` | каталог хоста, видимый песочницей как `/workspace` | `docker-data/workspace` |

## Инструменты агента

- **Файлы** (`core/`): `read_file`, `write_file`, `edit_file`, `list_dir` — работа
  только внутри каталога владельца в workspace.
- **Shell** (`core/tools/shell.py` + `infra/sandbox/`): `shell` — bash (или `pwsh`,
  PowerShell 7) в одноразовом контейнере без сети. Команды вне своего workspace
  модель помечает (`folder`, `changes_files`), и приложение спрашивает у владельца
  подтверждение; каталог монтируется на каждый вызов в режиме ro/rw.
- **Память**: `remember_fact`, `recall_facts`; контекст уплотняется автоматически
  при переполнении окна.
- **Скиллы**: `web_search`, `fetch_url`, `github_*`, `create/list/cancel_reminder`,
  `calendar_*`, `tsu_schedule`, `tsu_find_group`, `smart_home_*` — инструкции для модели в
  `core/prompts/skills/<имя>/SKILL.md`.

## Тесты

```sh
python -m unittest discover -s core/tests -t .
python -m unittest discover -s interfaces/tests -t .
python -m unittest infra.sandbox.test_permissions
python -m unittest discover -s skills/tests -t .
```

Тесты не ходят в сеть: ответы сервисов подменяются заглушками. Сетевые проверки
скиллов — руками через CLI из `skills/README.md` (без затрат на модель).
