# Локальная инфраструктура

Команды выполняются из корня репозитория. Нужны Docker с Linux-контейнерами, Compose v2 и Python 3.10+ на хосте. На Windows подходит Docker Desktop.

## Запуск

1. Создайте выделенный каталог командой `python -c "from pathlib import Path; Path('docker-data/workspace').mkdir(parents=True, exist_ok=True)"`. Другой каталог можно указать в `SANDBOX_WORKSPACE` в корневом `.env`. В Linux владельцу каталога должны соответствовать `SANDBOX_UID` и `SANDBOX_GID` (по умолчанию оба 1000).
2. Для реальных запросов добавьте в корневой `.env` строку `OPENAI_API_KEY=...`. Файл игнорируется Git. Compose передаёт ключ только шлюзу.
3. Выполните `docker compose build sandbox` и `docker compose up -d gateway`. Готовность шлюза можно проверить запросом GET к `http://127.0.0.1:4000/v1/models`. Для остановки выполните `docker compose down`.

Шлюз слушает только loopback хоста. Клиент ядра по умолчанию использует этот адрес и имя `default`. Модель задаётся переменной `GATEWAY_MODEL` (по умолчанию `openai/gpt-4o-mini`). При переходе на другого провайдера укажите его модель, настройте ключ в gateway-сервисе и повторите `docker compose up -d gateway`.

## Shell

```sh
python -m infra.sandbox.tool 'echo hello > hello.txt'
python -m infra.sandbox.tool --shell pwsh 'Get-Content hello.txt'
python -m infra.sandbox.tool --timeout 1 'sleep 10'
```

Каждый вызов создаёт одноразовый контейнер без внешней сети. Каталог `/workspace` доступен для записи и сохраняется между вызовами. Ответ содержит `stdout`, `stderr`, `exit_code`, `timed_out` и `truncated`. Лимит каждого потока — 8192 байта. По умолчанию тайм-аут команды — 30 секунд, максимум — 120. Истечение тайм-аута даёт код 124.

Рабочий каталог можно ограничить папкой внутри `/workspace` — запрос передаёт поле `cwd`,
runner проверяет, что путь не выходит за workspace, и запускает команду в нём:

```sh
python -m infra.sandbox.tool --cwd /workspace/<папка> 'ls'
```

Агент подключает `shell` сам: `interfaces/agent.py::build_agent` вызывает
`shell_tool_for(workspace.root)` — если каталог файлов владельца лежит внутри
песочницы, инструмент регистрируется с его `cwd`, и `shell` видит те же файлы,
что `read_file`/`write_file` (вне песочницы инструмент не регистрируется).
Runner вшит в образ: после изменения `infra/sandbox/` пересоберите
`docker compose build sandbox`. Проверка регистрации — в `infra/tests/test_shell_tool.py`.

## Сквозная проверка

`python -m infra.smoke` вызывает шлюз, передаёт полученный tool call в реестр ядра, выполняет shell в Docker и возвращает результат модели.

Без ключа запустите отдельный тестовый шлюз с детерминированным локальным HTTP-провайдером. Потребуется Compose 2.24.4+ для переопределения порта. Пример для PowerShell:

```powershell
docker compose -p aiagent-infra-check -f docker-compose.yml -f infra/check/compose.yaml up -d
$env:LLM_GATEWAY_URL = 'http://127.0.0.1:14000/v1'
python -m infra.smoke
docker compose -p aiagent-infra-check -f docker-compose.yml -f infra/check/compose.yaml logs --no-log-prefix gateway | python -m infra.observability.report
Remove-Item Env:LLM_GATEWAY_URL
docker compose -p aiagent-infra-check -f docker-compose.yml -f infra/check/compose.yaml down
```

После запуска дождитесь появления `default` в `/v1/models`. Каждый успешный тест добавляет два запроса и 28 условных токенов. Для рабочего шлюза используйте `docker compose logs --no-log-prefix gateway | python -m infra.observability.report`. Отчёт суммирует доступные после ротации события `llm.request`. Они содержат идентификатор вызова, модель, статус, длительность и расход токенов. Текст сообщений в эти события не записывается.

## Исполнение команды после согласия пользователя

Доверенный вызывающий код импортирует асинхронный адаптер:

```python
from pathlib import Path
from infra.sandbox.executor import run_approved

# directory — сохранённый канонический каталог из подтверждённого запроса.
result = await run_approved(directory, "ro", "pwsh", "Get-Content result.txt", 15)
```

Сигнатура: `async def run_approved(directory: Path, mode: str, shell: str, command: str, timeout: int = 30) -> dict`. Допустимы ro/rw, bash/pwsh, 1–120 секунд. Результат содержит stdout, stderr, exit_code, timed_out и truncated. Ошибки пути, запуска или очистки приходят исключением. Отмена через asyncio.Task.cancel() передаётся адаптеру. Дождитесь завершения задачи, чтобы дождаться очистки.

Core проверяет владельца, задачу, действие и идентичность выбранного каталога на момент использования разрешения. Он передаёт точные одобренные параметры напрямую адаптеру. Путь — локальный канонический абсолютный каталог, показанный пользователю. Адаптер не может восстановить по строке прежнюю идентичность каталога, заменённого обычной директорией до вызова. Передача исходного псевдонима с его повторным разрешением после согласия нарушает контракт.

Используйте доверенный локальный Docker Engine. На Windows адаптер фиксирует компоненты пути открытыми дескрипторами, запрещает reparse points. На нативном Linux он открывает компоненты относительно родительских дескрипторов с O_NOFOLLOW и передаёт локальному демону путь через /proc. На Linux клиент и демон должны видеть один host PID namespace. Пользователь с административным контролем над Docker или хостом находится за границей изоляции.

Воспроизведение: `docker compose build sandbox`, затем `python -m unittest infra.sandbox.test_permissions -v`. Docker Desktop должен работать в режиме Linux-контейнеров. Тестам не нужен ключ LLM.
