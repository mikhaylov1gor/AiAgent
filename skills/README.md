# Скиллы ассистента

Пакет `skills/` — дополнительные инструменты агента: поиск в интернете, GitHub,
напоминания, личный календарь Google и расписание ТГУ. Все инструменты наследуются
от `core.tools.base.Tool` и регистрируются в агенте через `create_skill_tools()`
(вызывается из `interfaces/agent.py::build_agent`).

Два ограничения по дизайну:

- **Только стандартная библиотека Python.** Ядро и скиллы не требуют `pip install`.
- **Скиллы выполняются на хосте**, не в песочнице: контейнер песочницы без сети,
  а скиллам нужен интернет. Файлы им, наоборот, не нужны — у них свои хранилища.

Настройки берутся из переменных окружения, с откатом на корневой `.env`
(`shared/config.py::setting`). Секреты — только в `.env` (он в `.gitignore`).

Каждый модуль можно запустить из терминала — так скилл проверяется без вызова
модели и без траты платных запросов.

## Сводка

| Скилл | Инструменты агента | Переменные | CLI |
|---|---|---|---|
| Поиск | `web_search`, `fetch_url` | — | `python -m skills.web_search search "запрос"` |
| GitHub | `github_*` (6 шт.) | `GITHUB_TOKEN?`, `GITHUB_DEFAULT_REPO` | `python -m skills.github file README.md` |
| Напоминания | `create_reminder`, `list_reminders`, `cancel_reminder` | `TELEGRAM_BOT_TOKEN?` | `python -m skills.reminders add "текст" --in-minutes 30` |
| Календарь | `calendar_*` (5 шт.) | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | `python -m skills.calendar auth` |
| Расписание ТГУ | `tsu_schedule`, `tsu_find_group` | `TSU_GROUP_ID` | `python -m skills.tsu_schedule schedule` |
| Умный дом | `smart_home_*` (5 шт.) | `YANDEX_IOT_TOKEN?` | `python -m skills.smart_home devices` |

`?` — необязательная переменная. Инструменты календаря и умного дома не регистрируются,
пока не заданы `GOOGLE_CLIENT_ID` и `YANDEX_IOT_TOKEN`; остальные скиллы работают сразу.

## Поиск в интернете

Цепочка источников без API-ключей: DuckDuckGo (lite, затем html) → Bing RSS →
Wikipedia API. Если источник недоступен или заблокирован, используется следующий.
`fetch_url` скачивает страницу и вычищает навигацию и скрипты; локальные и
приватные адреса запрещены, тело ответа ограничено.

```sh
python -m skills.web_search search "tomsk bus 21 schedule"
python -m skills.web_search fetch "https://docs.python.org/3/library/unittest.html"
```

## GitHub

REST API GitHub (`api.github.com`) с версионированными заголовками. Без
`GITHUB_TOKEN` — чтение публичных репозиториев, лимит 60 запросов в час. Инструменты: поиск репозиториев, чтение файла или каталога,
список коммитов, список issues, issue с комментариями, создание issue, работа
с pull request'ами (список, создание, мерж), создание ветки и коммит файла
(запись — только с токеном). Когда `repo` не указан, используется `GITHUB_DEFAULT_REPO`.

```sh
python -m skills.github search "litellm gateway"
python -m skills.github commits --repo python/cpython --limit 5
python -m skills.github issue 3
```

## Напоминания

Хранятся в общей SQLite-базе (таблица `skill_reminders`, время в UTC) рядом с
сессиями и фактами. Разовые («завтра в 18:00») и повторяющиеся («каждый будний
день в 9:00» — `--every day --weekdays 1,2,3,4,5 --until 2027-01-31`).

Доставкой занимается `ReminderScheduler` — фоновая задача, которая раз в 30 секунд
забирает наступившие напоминания (раз в 5 секунд). Он запускается внутри CLI и Telegram-бота;
атомарный «забор» из базы не даёт отправить одно напоминание дважды, даже если
запущены оба интерфейса. Куда доставлять: в Telegram, если заданы
`TELEGRAM_BOT_TOKEN` и числовой `ASSISTANT_OWNER_ID`; на Windows — только
всплывающее уведомление (toast), на остальных системах — консоль CLI. Тост
показывается штатным центром уведомлений через PowerShell (WinRT), без pip.
Пропущенные приходят при ближайшей проверке с пометкой.

Служба планировщика Windows: `python -m skills.reminders service --install`
создаёт задачу `AiAgentReminders`, которая раз в минуту запускает проверку
(`check`) без окна через pythonw — напоминания приходят даже при закрытом CLI.
`service --uninstall` удаляет задачу.

```sh
python -m skills.reminders add "позвонить в деканат" --at "2026-12-08T10:00"
python -m skills.reminders add "выключить чайник" --in-seconds 90
python -m skills.reminders add "таблетки" --at 09:00 --every day --until 2027-01-31
python -m skills.reminders list --all
python -m skills.reminders cancel 3
```

## Личный календарь Google

OAuth «Desktop app» на стандартной библиотеке: браузер открывается сам, код
подтверждения приходит на локальный `http://127.0.0.1:<порт>`, токены сохраняются
в `docker-data/google-token.json` (каталог игнорируется Git). Права — только на
события календаря (`calendar.events`). Access-токен обновляется по refresh-токену
автоматически.

Инструменты: список событий за период, поиск по словам, создание (с опциональным
popup-напоминанием), изменение, удаление. Время — местное; дата без времени —
событие на весь день; без `end` событие длится час.

```sh
python -m skills.calendar auth
python -m skills.calendar list 2026-12-08 2026-12-14
python -m skills.calendar search "дедлайн"
python -m skills.calendar create "Обед с Аней" --start 2026-12-09T13:00
```

### Как получить GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET

1. Откройте <https://console.cloud.google.com/> и создайте проект (например,
   `personal-assistant`) — либо выберите существующий.
2. Меню → **APIs & Services → Library** → найдите **Google Calendar API** → **Enable**.
3. **APIs & Services → OAuth consent screen** (в новом интерфейсе — **Clients →
   Configure consent screen**): тип **External**; имя приложения, вашу почту;
   при желании добавьте себя в **Test users**. Scope добавлять не нужно — его
   запрашивает сам клиент.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   тип **Desktop app**. Скопируйте **Client ID** и **Client secret**.
5. Впишите их в `.env`:
   ```
   GOOGLE_CLIENT_ID=1234-abc.apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=GOCSPX-...
   ```
6. Выполните `python -m skills.calendar auth`, войдите своим Google-аккаунтом
   и разрешите доступ к событиям. Готово — инструменты календаря появятся
   у агента при следующем запуске.

Пока приложение в статусе **Testing**, refresh-токен живёт 7 дней: раз в неделю
повторяйте шаг 6, либо переведите приложение в **In production** (Google покажет
предупреждение «не проверено» — для личного использования это нормально).

## Расписание ТГУ (InTime)

Открытое API `https://intime.tsu.ru/api/web/v1`, только GET-запросы, ответы
кэшируются на 10 минут. Группа владельца задаётся `TSU_GROUP_ID`; `tsu_find_group`
ищет группу по номеру по всем факультетам (запросы идут параллельно, сбойные
повторяются, дубль-группы с одним id схлопываются). Время пар InTime отдаёт в
секундах от полуночи UTC — показывается по Томску (+07), первая пара 08:45.

```sh
python -m skills.tsu_schedule find 862402        # id группы для .env
python -m skills.tsu_schedule schedule           # текущая неделя вашей группы
python -m skills.tsu_schedule schedule 2026-12-08 2026-12-14
```

## Умный дом Яндекса

Пользовательский IoT API `https://api.iot.yandex.net/v1.0` (`/user/info`,
`/devices/actions`, `/scenarios/{id}/actions`). Нужен OAuth-токен с правами
`iot:view` и `iot:control`: устройство меняется по-настоящему, поэтому модели
инструмент предписывает называть устройство и состояние до вызова.

Инструменты: список устройств с комнатами, датчиками и состояниями; управление
отдельным устройством (вкл/выкл, яркость, температура и другие возможности);
управление комнатой целиком — «включи свет на кухне» (фильтр по виду: свет,
розетки и т.д.); список сценариев и запуск сценария по имени.

### Как получить YANDEX_IOT_TOKEN

1. Создайте приложение на <https://oauth.yandex.ru/client/new>: платформа
   **«Веб-сервисы»**, Redirect URI `https://oauth.yandex.ru/verification_code`.
2. В доступах отметьте **«Умный дом»** (`iot:view`, `iot:control`) — доступны после
   включения в [Дом с Алисой](https://dialogs.yandex.ru/developer/) хотя бы
   тестового устройства.
3. Впишите `YANDEX_CLIENT_ID=<client_id>` в `.env` и выполните
   `python -m skills.smart_home auth --client-id <client_id>` — откроется страница
   входа. Скопируйте `access_token` из адресной строки после подтверждения.
4. Добавьте в `.env` строку `YANDEX_IOT_TOKEN=<токен>`. Готово — инструменты
   появятся у агента при следующем запуске.

```sh
python -m skills.smart_home devices
python -m skills.smart_home set "лампа" true
python -m skills.smart_home room "кухня" true --kind light
python -m skills.smart_home set "лампа" 70 --capability brightness
python -m skills.smart_home run "Вечерний свет"
```

## Тесты

Заглушки транспорта — в `skills/tests/support.py`: ответы по сценарию, без сети.

```sh
python -m unittest discover -s skills/tests -t .
python -m unittest skills.tests.test_reminders -v   # один модуль
```
