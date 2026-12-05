"""Личный календарь Google: просмотр, поиск, создание, изменение и удаление событий.

OAuth «Desktop app» на стандартной библиотеке: `python -m skills.calendar auth`
открывает браузер, код подтверждения приходит на локальный http-сервер, токены
хранятся в docker-data/google-token.json. Права — только на события календаря.
"""

from __future__ import annotations

import argparse
import json
import re
import webbrowser
from datetime import date, datetime, time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from core.tools.base import Tool, ToolError
from shared.config import ROOT, setting
from skills import cli, http
from skills.reminders import MONTHS

API = "https://www.googleapis.com/calendar/v3"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = ("https://www.googleapis.com/auth/calendar.events",)
AUTH_TIMEOUT = 300  # сколько секунд ждать входа через браузер
MAX_REMIND_MINUTES = 40320  # ограничение Google для popup-напоминаний

DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def token_path() -> Path:
    return Path(setting("GOOGLE_TOKEN_PATH") or ROOT / "docker-data" / "google-token.json")


class TokenStore:
    """JSON-файл: access-токен, refresh-токен и expires_at (срок access с запасом)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else token_path()

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, tokens: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(tokens, ensure_ascii=False, indent=1), encoding="utf-8")


def _now() -> float:
    return datetime.now(timezone.utc).timestamp()


def _with_deadline(tokens: dict) -> dict:
    """expires_at с запасом в минуту, чтобы не отправить уже истёкший токен."""
    return {**tokens, "expires_at": _now() + tokens.get("expires_in", 3600) - 60}


def _token_request(payload: dict, fetch: Callable) -> dict:
    """Обмен на токены: Google ждёт form-encoded тело, не JSON."""
    data = fetch("POST", TOKEN_URL, body=urlencode(payload)).json()
    if "access_token" not in data:
        detail = data.get("error_description") or str(data)
        raise ToolError(f"Google did not return a token: {detail}")
    return data


class _Callback(BaseHTTPRequestHandler):
    """Принимает код подтверждения: GET /?code=... либо ?error=..."""

    result: str | None = None
    error: str | None = None

    def do_GET(self):
        query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
        if "code" in query:
            _Callback.result = query["code"]
            text = ("<html><body><h2>Токен получен.</h2>Можно закрыть эту вкладку "
                    "и вернуться в терминал.</body></html>")
        else:
            _Callback.error = query.get("error", "no code in the callback")
            text = ("<html><body><h2>Вход не удался.</h2>Вернитесь в терминал "
                    "и повторите python -m skills.calendar auth</body></html>")
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _CallbackServer(HTTPServer):
    def handle_timeout(self):
        pass  # handle_request() вернётся, и цикл авторизации проверит дедлайн


def authorize(client_id: str, client_secret: str, store: TokenStore, open_browser: bool = True,
              fetch: Callable = http.request, port: int = 0) -> dict:
    """Вход через браузер: локальный приём кода -> обмен на токены -> сохранение."""
    if not client_id or not client_secret:
        raise ToolError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not set: create an OAuth client "
                        "of type 'Desktop app' in Google Cloud and put both values into .env")
    _Callback.result, _Callback.error = None, None
    server = _CallbackServer(("127.0.0.1", port), _Callback)
    server.timeout = 2  # чтобы handle_request() не ждал вечно без проверки дедлайна
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",  # refresh-токен выдаётся даже при повторном входе
    }
    url = f"{AUTH_URL}?{urlencode(params)}"
    print("Открываю браузер для входа в Google. Если он не открылся, пройдите по ссылке:\n" + url)
    if open_browser:
        webbrowser.open(url)
    try:
        deadline = _now() + AUTH_TIMEOUT
        while _Callback.result is None and _Callback.error is None and _now() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if _Callback.error:
        raise ToolError(f"Google sign-in failed: {_Callback.error}")
    if _Callback.result is None:
        raise ToolError(f"no confirmation code within {AUTH_TIMEOUT} seconds")
    tokens = _with_deadline(_token_request({
        "code": _Callback.result,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }, fetch))
    store.save(tokens)
    return tokens


def describe_error(exc: http.HttpError) -> str:
    if exc.status == 401:
        return "Google rejected the token (401): run `python -m skills.calendar auth` again"
    if exc.status == 403:
        return "Google refused the request (403): check the calendar scope or API quota"
    if exc.status == 404:
        return "not found (404): wrong event id"
    return f"Google API error {exc.status}: {exc.body[:300]}"


class Calendar:
    """Календарь Google: сам обновляет access-токен по refresh-токену."""

    def __init__(self, client_id: str | None = None, client_secret: str | None = None,
                 store: TokenStore | None = None, fetch: Callable = http.request) -> None:
        self.client_id = client_id or setting("GOOGLE_CLIENT_ID")
        self.client_secret = client_secret or setting("GOOGLE_CLIENT_SECRET")
        self.store = store or TokenStore()
        self.fetch = fetch

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        tokens = self.store.load()
        if not tokens.get("access_token") or not tokens.get("refresh_token"):
            raise ToolError("Google calendar is not connected: run `python -m skills.calendar auth` first")
        if tokens.get("expires_at", 0) <= _now():
            tokens = _with_deadline(_token_request({
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": tokens["refresh_token"],
                "grant_type": "refresh_token",
            }, self.fetch))
            self.store.save(tokens)
        headers = {"Authorization": "Bearer " + tokens["access_token"]}
        try:
            response = self.fetch(method, http.with_query(API + path, params), headers=headers, body=body)
        except http.HttpError as exc:
            raise ToolError(describe_error(exc)) from exc
        return response.json() if response.body.strip() else {}  # DELETE отвечает без тела


def parse_moment(value: str) -> datetime:
    """Локальный ISO-момент или дата (полночь) -> aware datetime."""
    value = " ".join(str(value or "").split())
    if DATE_ONLY.fullmatch(value):
        return datetime.combine(date.fromisoformat(value), time(0, 0)).astimezone()
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise ToolError(f"cannot parse the time {value!r}: use ISO format like 2026-12-08T18:00 "
                        "or a date 2026-12-08 for an all-day event") from None
    return parsed.astimezone() if parsed.tzinfo is None else parsed


def moment_field(value: str, end: bool = False) -> dict:
    """start/end события: дата без времени — весь день (у end у Google дата исключающая)."""
    if DATE_ONLY.fullmatch(value.strip()):
        day = date.fromisoformat(value.strip())
        if end:
            day += timedelta(days=1)
        return {"date": day.isoformat()}
    return {"dateTime": parse_moment(value).isoformat(timespec="minutes")}


def event_times(start: str, end: str | None) -> dict:
    """Пара start/end события; без end — час для времени, тот же день для всей даты."""
    start_field = moment_field(start)
    if end:
        return {"start": start_field, "end": moment_field(end, end=True)}
    if "date" in start_field:
        return {"start": start_field, "end": moment_field(start, end=True)}
    finish = parse_moment(start) + timedelta(hours=1)
    return {"start": start_field, "end": {"dateTime": finish.isoformat(timespec="minutes")}}


def range_field(value: str, closing: bool) -> str:
    """timeMin/timeMax выборки: дата-конец включает весь этот день по местному времени."""
    moment = parse_moment(value)
    if closing and DATE_ONLY.fullmatch(" ".join(value.split())):
        moment = moment + timedelta(hours=23, minutes=59, seconds=59)
    return moment.isoformat(timespec="seconds")


def show_moment(value: dict | None) -> str:
    """Момент события для человека: «8 декабря 18:00» или «8 декабря (весь день)»."""
    if not value:
        return ""
    if "date" in value:
        day = date.fromisoformat(value["date"])
        return f"{day.day} {MONTHS[day.month - 1]} (весь день)"
    moment = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00")).astimezone()
    return f"{moment.day} {MONTHS[moment.month - 1]} {moment:%H:%M}"


def event_view(item: dict) -> dict:
    start, end = item.get("start") or {}, item.get("end") or {}
    if "date" in start and "date" in end:
        first = date.fromisoformat(start["date"])
        last = date.fromisoformat(end["date"]) - timedelta(days=1)  # у Google end исключающий
        day = lambda d: f"{d.day} {MONTHS[d.month - 1]}"
        span = day(first) if first == last else f"{day(first)} – {day(last)}"
        when = f"{span} (весь день)"
    else:
        when = f"{show_moment(start)} – {show_moment(end)}"
    view = {
        "id": item.get("id"),
        "summary": item.get("summary") or "(без названия)",
        "when": when,
        "location": item.get("location"),
        "description": item.get("description"),
        "link": item.get("htmlLink"),
    }
    return {key: value for key, value in view.items() if value}


def local_now() -> datetime:
    return datetime.now().astimezone()


class ListEvents(Tool):
    name = "calendar_list_events"
    parameters = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Inclusive start, local ISO time 2026-12-08T18:00; "
                                                      "a date alone starts at its midnight"},
            "end": {"type": "string", "description": "End of the range; a date alone includes that whole day"},
            "limit": {"type": "integer", "description": "Maximum number of events, 1 to 100"},
        },
        "required": ["start", "end"],
        "additionalProperties": False,
    }

    def __init__(self, calendar: Calendar) -> None:
        self.calendar = calendar
        now = local_now()
        self.description = (f"List the user's Google Calendar events in a time range. "
                            f"Current local time: {now:%Y-%m-%d %H:%M}.")

    def execute(self, start: str, end: str, limit: int = 20) -> dict:
        limit = min(max(int(limit), 1), 100)
        params = {"timeMin": range_field(start, False), "timeMax": range_field(end, True),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": str(limit)}
        data = self.calendar.call("GET", "/calendars/primary/events", params=params)
        events = [event_view(item) for item in data.get("items", [])]
        return {"count": len(events), "events": events}


class SearchEvents(Tool):
    name = "calendar_search_events"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Words to search for in title, description, location"},
            "start": {"type": "string", "description": "Optional: narrow the search from this time"},
            "end": {"type": "string", "description": "Optional: narrow the search until this time"},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(self, calendar: Calendar) -> None:
        self.calendar = calendar
        self.description = "Search Google Calendar events by words in their title, description or location."

    def execute(self, query: str, start: str | None = None, end: str | None = None) -> dict:
        params = {"q": query, "singleEvents": "true", "maxResults": "25"}
        if start:
            params["timeMin"] = range_field(start, False)
        if end:
            params["timeMax"] = range_field(end, True)
        data = self.calendar.call("GET", "/calendars/primary/events", params=params)
        events = [event_view(item) for item in data.get("items", [])]
        return {"count": len(events), "events": events}


class CreateEvent(Tool):
    name = "calendar_create_event"
    parameters = {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Event title"},
            "start": {"type": "string", "description": "Local ISO time 2026-12-08T18:00; "
                                                       "a date alone creates an all-day event"},
            "end": {"type": "string", "description": "Optional: local ISO time; "
                                                     "default is one hour after start (one day for all-day)"},
            "description": {"type": "string"},
            "location": {"type": "string"},
            "remind_minutes": {"type": "integer", "description": "Popup reminder minutes before the event, "
                                                                 f"0 to {MAX_REMIND_MINUTES}"},
        },
        "required": ["summary", "start"],
        "additionalProperties": False,
    }

    def __init__(self, calendar: Calendar) -> None:
        self.calendar = calendar
        now = local_now()
        self.description = (f"Create an event in the user's Google Calendar. "
                            f"Current local time: {now:%Y-%m-%d %H:%M}. "
                            "Tell the user the exact time you scheduled.")

    def execute(self, summary: str, start: str, end: str | None = None, description: str | None = None,
                location: str | None = None, remind_minutes: int | None = None) -> dict:
        summary = " ".join(str(summary).split())
        if not summary:
            raise ToolError("summary must not be empty")
        body = {"summary": summary, **event_times(start, end or None)}
        if description:
            body["description"] = description
        if location:
            body["location"] = location
        if remind_minutes is not None:
            if type(remind_minutes) is not int or not 0 <= remind_minutes <= MAX_REMIND_MINUTES:
                raise ToolError(f"remind_minutes must be between 0 and {MAX_REMIND_MINUTES}")
            body["reminders"] = {"useDefault": False,
                                 "overrides": [{"method": "popup", "minutes": remind_minutes}]}
        return event_view(self.calendar.call("POST", "/calendars/primary/events", body=body))


class UpdateEvent(Tool):
    name = "calendar_update_event"
    parameters = {
        "type": "object",
        "properties": {
            "event_id": {"type": "string", "description": "Event id from calendar_list_events or search"},
            "summary": {"type": "string"},
            "start": {"type": "string", "description": "New start; without end the duration resets to the default"},
            "end": {"type": "string"},
            "description": {"type": "string", "description": "Pass an empty string to remove"},
            "location": {"type": "string", "description": "Pass an empty string to remove"},
            "remind_minutes": {"type": "integer"},
        },
        "required": ["event_id"],
        "additionalProperties": False,
    }

    def __init__(self, calendar: Calendar) -> None:
        self.calendar = calendar
        self.description = ("Change an event in the user's Google Calendar: title, time, place, "
                            "description or reminder. Only the passed fields change.")

    def execute(self, event_id: str, summary: str | None = None, start: str | None = None,
                end: str | None = None, description: str | None = None, location: str | None = None,
                remind_minutes: int | None = None) -> dict:
        body: dict = {}
        if summary:
            body["summary"] = summary
        if start:
            body.update(event_times(start, end or None))
        elif end:
            body["end"] = moment_field(end, end=True)
        if description is not None:
            body["description"] = description
        if location is not None:
            body["location"] = location
        if remind_minutes is not None:
            if type(remind_minutes) is not int or not 0 <= remind_minutes <= MAX_REMIND_MINUTES:
                raise ToolError(f"remind_minutes must be between 0 and {MAX_REMIND_MINUTES}")
            body["reminders"] = {"useDefault": False,
                                 "overrides": [{"method": "popup", "minutes": remind_minutes}]}
        if not body:
            raise ToolError("pass at least one field to change")
        path = f"/calendars/primary/events/{event_id}"
        return event_view(self.calendar.call("PATCH", path, body=body))


class DeleteEvent(Tool):
    name = "calendar_delete_event"
    description = "Delete an event from the user's Google Calendar by its id."
    parameters = {"type": "object", "properties": {"event_id": {"type": "string"}},
                  "required": ["event_id"], "additionalProperties": False}

    def __init__(self, calendar: Calendar) -> None:
        self.calendar = calendar

    def execute(self, event_id: str) -> dict:
        self.calendar.call("DELETE", f"/calendars/primary/events/{event_id}")
        return {"id": event_id, "status": "deleted"}


TOOLS = (ListEvents, SearchEvents, CreateEvent, UpdateEvent, DeleteEvent)


def create_calendar_tools(calendar: Calendar | None = None) -> list[Tool]:
    """Инструменты календаря; без GOOGLE_CLIENT_ID список пуст — скилл не настроен."""
    calendar = calendar or Calendar()
    if not calendar.client_id or not calendar.client_secret:
        return []
    return [tool(calendar) for tool in TOOLS]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Личный календарь Google")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("auth", help="войти через браузер и сохранить токен")
    listing = commands.add_parser("list", help="события за период")
    listing.add_argument("start")
    listing.add_argument("end")
    searching = commands.add_parser("search", help="поиск событий по словам")
    searching.add_argument("query")
    creating = commands.add_parser("create", help="создать событие")
    creating.add_argument("summary")
    creating.add_argument("--start", required=True, help="начало: 2026-12-08T18:00 или дата (весь день)")
    creating.add_argument("--end", help="конец; по умолчанию час (или весь день)")
    creating.add_argument("--location")
    creating.add_argument("--description")
    args = parser.parse_args(argv)
    calendar = Calendar()
    if args.command == "auth":
        tokens = authorize(calendar.client_id, calendar.client_secret, calendar.store)
        print(json.dumps({"saved": str(calendar.store.path), "expires_in": tokens.get("expires_in"),
                          "scope": tokens.get("scope")}, ensure_ascii=False, indent=1))
        return
    if args.command == "list":
        result = ListEvents(calendar).execute(args.start, args.end)
    elif args.command == "search":
        result = SearchEvents(calendar).execute(args.query)
    else:
        result = CreateEvent(calendar).execute(args.summary, args.start, args.end, args.description, args.location)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli.run(main)
