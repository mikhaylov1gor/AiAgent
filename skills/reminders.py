"""Напоминания владельцу: разовые и по расписанию, с доставкой в Telegram или в консоль.

Хранятся в общей SQLite-базе (таблица skill_reminders), время — в UTC.
ReminderScheduler работает внутри процесса CLI или Telegram-бота: регулярно
забирает наступившие напоминания и отправляет их.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import calendar
import json
import logging
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape
from typing import Any, Callable

from core.tools.base import Tool, ToolError
from shared.config import ROOT, database_path, owner_id, setting
from shared.db import Database
from skills import cli, http

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 5
STALE_CLAIM_SECONDS = 300  # заявка старше этого срока считается брошенной
MISSED_MINUTES = 60  # позже этого срока напоминание помечается как пропущенное
MAX_ATTEMPTS = 5
REPEATS = ("day", "week", "month")
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(wall: datetime) -> datetime:
    """Наивное локальное время (часовой пояс системы) — в UTC."""
    return wall.astimezone().astimezone(timezone.utc)


def local(moment: datetime) -> datetime:
    """Момент UTC — в локальном времени системы."""
    return moment.astimezone()


def _future(moment: datetime, value: str, now: datetime) -> datetime:
    if moment <= now:
        raise ToolError(f"{value} is already past")
    return moment


def parse_moment(value: str | None, now: datetime) -> datetime:
    """Момент из строки: дата и время, только дата (09:00) или только время (ближайшее)."""
    value = " ".join(str(value or "").split())
    if not value:
        raise ToolError("pass the time: at (for example 2026-12-06T18:00) or in_minutes")
    today = local(now).date()
    try:
        if len(value) == 10:  # только дата — на 09:00
            return _future(to_utc(datetime.combine(date.fromisoformat(value), time(9, 0))), value, now)
        if len(value) == 5:  # только время — сегодня или завтра
            clock = time.fromisoformat(value)
            moment = to_utc(datetime.combine(today, clock))
            return moment if moment > now else to_utc(datetime.combine(today + timedelta(days=1), clock))
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise ToolError(f"cannot parse the time {value!r}: use ISO format like 2026-12-06T18:00, "
                        "a date, or 18:00") from None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else to_utc(parsed)


def describe(moment: datetime, now: datetime) -> str:
    """Момент для человека: «сегодня в 18:00», «завтра в 09:00», «вторник, 8 декабря в 12:30»."""
    moment, today = local(moment), local(now).date()
    clock, day = moment.strftime("%H:%M"), moment.date()
    if day == today:
        return f"сегодня в {clock}"
    if day == today + timedelta(days=1):
        return f"завтра в {clock}"
    if day == today - timedelta(days=1):
        return f"вчера в {clock}"
    name = f"{WEEKDAYS[day.weekday()]}, {day.day} {MONTHS[day.month - 1]}"
    return f"{name} {day.year if day.year != today.year else ''}".rstrip() + f" в {clock}"


def add_month(wall: datetime) -> datetime:
    year, month = (wall.year + 1, 1) if wall.month == 12 else (wall.year, wall.month + 1)
    return wall.replace(year=year, month=month,
                        day=min(wall.day, calendar.monthrange(year, month)[1]))


def next_occurrence(due: datetime, repeat: str, weekdays: list[int] | None, until: date | None,
                    now: datetime) -> datetime | None:
    """Следующее срабатывание повтора после due; None — повтор закончился."""
    wall = local(due).replace(tzinfo=None)  # арифметика ведётся в локальном времени
    for _ in range(400):
        wall = add_month(wall) if repeat == "month" else wall + timedelta(days=7 if repeat == "week" else 1)
        if repeat == "day" and weekdays and wall.isoweekday() not in weekdays:
            continue
        candidate = to_utc(wall)
        if until and candidate > to_utc(datetime.combine(until, time(23, 59, 59))):
            return None
        if candidate > now:
            return candidate
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_reminders (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    text TEXT NOT NULL,
    due_at TEXT NOT NULL,
    repeat TEXT,
    weekdays TEXT,
    until TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    claimed_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS skill_reminders_queue ON skill_reminders(owner, status, due_at);
"""
REPEAT_NAMES = {"day": "каждый день", "week": "каждую неделю", "month": "каждый месяц"}


def view(row, now: datetime | None = None) -> dict[str, Any]:
    """Напоминание для модели и человека."""
    due = datetime.fromisoformat(row["due_at"])
    repeat = REPEAT_NAMES.get(row["repeat"]) if row["repeat"] else None
    if repeat and row["weekdays"]:
        repeat += " (" + ", ".join(WEEKDAYS[day - 1] for day in sorted(json.loads(row["weekdays"]))) + ")"
    return {
        "id": row["id"],
        "text": row["text"],
        "at": local(due).strftime("%Y-%m-%d %H:%M"),
        "when": describe(due, now or utcnow()),
        "repeat": repeat,
        "until": row["until"],
        "status": row["status"],
    }


def one(conn, owner: str, reminder_id: int) -> dict:
    row = conn.execute("SELECT * FROM skill_reminders WHERE owner=? AND id=?", (owner, reminder_id)).fetchone()
    if row is None:
        raise ToolError(f"reminder #{reminder_id} does not exist")
    return row


def add(conn, owner: str, text: str, moment: datetime, every: str | None = None,
        weekdays: list[int] | None = None, until: date | None = None) -> dict:
    cursor = conn.execute(
        "INSERT INTO skill_reminders(owner,text,due_at,repeat,weekdays,until,created_at) VALUES (?,?,?,?,?,?,?)",
        (owner, text, moment.isoformat(), every, json.dumps(sorted(weekdays)) if weekdays else None,
         until.isoformat() if until else None, utcnow().isoformat()))
    return one(conn, owner, cursor.lastrowid)


def listing(conn, owner: str, include_done: bool = False, now: datetime | None = None) -> list[dict]:
    query = "SELECT * FROM skill_reminders WHERE owner=?" + ("" if include_done else " AND status='pending'")
    return [view(row, now) for row in conn.execute(query + " ORDER BY status='pending' DESC, due_at", (owner,))]


def cancel(conn, owner: str, reminder_id: int, now: datetime | None = None) -> dict:
    row = one(conn, owner, reminder_id)
    if row["status"] != "pending":
        raise ToolError(f"reminder #{reminder_id} is already {row['status']}")
    conn.execute("UPDATE skill_reminders SET status='cancelled' WHERE id=?", (reminder_id,))
    return view(one(conn, owner, reminder_id), now)


def roll_to_weekday(moment: datetime, weekdays: list[int]) -> datetime:
    """Ближайший день из списка, начиная с moment."""
    wall = local(moment).replace(tzinfo=None)
    while wall.isoweekday() not in weekdays:
        wall += timedelta(days=1)
    return to_utc(wall)


def claim(conn, owner: str, now: datetime) -> list[dict]:
    """Забрать наступившие напоминания: помечает заявку и возвращает что отправить.

    Брошенные заявки (процесс умер во время отправки) освобождаются и считаются попыткой.
    """
    stale, stamp = (now - timedelta(seconds=STALE_CLAIM_SECONDS)).isoformat(), now.isoformat()
    conn.execute("UPDATE skill_reminders SET claimed_at=NULL, attempts=attempts+1 "
                 "WHERE owner=? AND status='pending' AND claimed_at<?", (owner, stale))
    taken = []
    for row in conn.execute("SELECT * FROM skill_reminders WHERE owner=? AND status='pending' AND due_at<=? "
                            "AND claimed_at IS NULL ORDER BY due_at", (owner, stamp)).fetchall():
        if row["attempts"] >= MAX_ATTEMPTS:
            conn.execute("UPDATE skill_reminders SET status='failed' WHERE id=?", (row["id"],))
            continue
        conn.execute("UPDATE skill_reminders SET claimed_at=? WHERE id=?", (stamp, row["id"]))
        taken.append(row)
    return taken


def complete(conn, owner: str, reminder_id: int, now: datetime) -> None:
    """Успешная отправка: разовое выполнено, повтор сдвигается на следующий раз."""
    row = one(conn, owner, reminder_id)
    if row["repeat"]:
        following = next_occurrence(datetime.fromisoformat(row["due_at"]), row["repeat"],
                                    json.loads(row["weekdays"]) if row["weekdays"] else None,
                                    date.fromisoformat(row["until"]) if row["until"] else None, now)
        if following is None:  # повтор закончился
            conn.execute("UPDATE skill_reminders SET claimed_at=NULL, status='done' WHERE id=?", (reminder_id,))
        else:
            conn.execute("UPDATE skill_reminders SET claimed_at=NULL, due_at=?, status='pending' WHERE id=?",
                         (following.isoformat(), reminder_id))
    else:
        conn.execute("UPDATE skill_reminders SET claimed_at=NULL, status='done' WHERE id=?", (reminder_id,))


def release(conn, owner: str, reminder_id: int) -> None:
    """Отправка не удалась: напоминание вернётся в очередь."""
    conn.execute("UPDATE skill_reminders SET claimed_at=NULL, attempts=attempts+1 WHERE owner=? AND id=?",
                 (owner, reminder_id))


def message_for(row: dict, now: datetime) -> str:
    due = datetime.fromisoformat(row["due_at"])
    if now - due > timedelta(minutes=MISSED_MINUTES):
        return f"Напоминание (пропущено, было: {describe(due, now)}): {row['text']}"
    return f"Напоминание: {row['text']}"


class ConsoleSink:
    """Печать в терминал — для работы через CLI."""

    async def __call__(self, message: str) -> None:
        print(f"\n[Напоминание] {message}", flush=True)


class WindowsToastSink:
    """Всплывающее уведомление Windows (toast) через PowerShell — без печати в консоль.

    Работает и внутри CLI/бота, и в задаче планировщика Windows. Неудачный показ —
    недоставленное напоминание: планировщик вернёт его в очередь и повторит.
    """

    APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

    async def __call__(self, message: str) -> None:
        await asyncio.to_thread(self._show, message)

    @staticmethod
    def _show(message: str) -> None:
        try:
            quotes = {"'": "&apos;"}
            xml = ("<toast><visual><binding template=\"ToastText02\">"
                   "<text id=\"1\">Напоминание</text>"
                   f"<text id=\"2\">{xml_escape(message, quotes)}</text>"
                   "</binding></visual></toast>")
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] | Out-Null\n"
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, "
                "ContentType = WindowsRuntime] | Out-Null\n"
                "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
                f"$xml.LoadXml('{xml}')\n"
                "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml\n"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                f"'{WindowsToastSink.APP_ID}').Show($toast)")
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
            done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                  capture_output=True, timeout=20)
            if done.returncode:
                detail = done.stderr.decode("cp1251", "replace").strip()[-300:] or f"exit code {done.returncode}"
                raise ToolError(f"Windows toast failed: {detail}")
        except subprocess.TimeoutExpired as exc:
            raise ToolError("Windows toast timed out") from exc


class TelegramSink:
    """Отправка владельцу через Bot API — без aiogram."""

    def __init__(self, token: str, chat_id: str, fetch: Callable = http.request) -> None:
        self.token, self.chat_id, self.fetch = token, chat_id, fetch

    async def __call__(self, message: str) -> None:
        response = await asyncio.to_thread(self.fetch, "POST",
                                           f"https://api.telegram.org/bot{self.token}/sendMessage",
                                           body={"chat_id": self.chat_id, "text": message})
        if not response.json().get("ok"):
            raise ToolError("Telegram did not accept the reminder")


def is_windows() -> bool:
    return os.name == "nt"


def default_sink(owner: str) -> Callable:
    """Куда отправлять: в Telegram с токеном бота и числовым id владельца, иначе
    всплывающее уведомление Windows (плюс консоль) или просто консоль."""
    token = setting("TELEGRAM_BOT_TOKEN")
    if token and owner.isascii() and owner.isdigit():
        return TelegramSink(token, owner)
    if is_windows():
        return WindowsToastSink()
    return ConsoleSink()


class ReminderScheduler:
    """Фоновая задача: раз в interval секунд отправляет наступившие напоминания."""

    def __init__(self, db, owner: str, sink: Callable | None = None, interval: float = INTERVAL_SECONDS,
                 clock: Callable = utcnow) -> None:
        self.db, self.owner, self.interval, self.clock = db, owner, interval, clock
        self.sink = sink or default_sink(owner)
        self._task: asyncio.Task | None = None

    def start(self) -> "ReminderScheduler":
        with self.db.transaction() as conn:
            conn.executescript(SCHEMA)
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Reminder tick failed")
            await asyncio.sleep(self.interval)

    async def tick(self) -> list[str]:
        """Отправить всё, что наступило; возвращает доставленные сообщения."""
        now = self.clock()
        with self.db.transaction() as conn:
            taken = claim(conn, self.owner, now)
        sent = []
        for row in taken:
            message = message_for(row, now)
            try:
                await self.sink(message)
            except Exception as exc:
                logger.warning("Reminder %s was not delivered: %s", row["id"], exc)
                with self.db.transaction() as conn:
                    release(conn, self.owner, row["id"])
                continue
            with self.db.transaction() as conn:
                complete(conn, self.owner, row["id"], now)
            sent.append(message)
        return sent

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def start_reminders(db, owner: str) -> ReminderScheduler:
    """Запустить планировщик в текущем цикле событий; остановить — через stop()."""
    return ReminderScheduler(db, owner).start()


TASK_NAME = "AiAgentReminders"


def _console_text(data: bytes) -> str:
    """Вывод консольных утилит Windows: пробуем utf-8, затем OEM-кодировку."""
    for encoding in ("utf-8", "cp866", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _launcher_path() -> Path:
    """cmd-файл, который задача планировщика запускает каждую минуту."""
    return ROOT / "docker-data" / "reminders-task.cmd"


def install_windows_task() -> str:
    """Зарегистрировать задачу: раз в минуту запускать проверку напоминаний без окна."""
    if not is_windows():
        raise ToolError("the scheduler task is Windows-only")
    python = Path(sys.executable).with_name("pythonw.exe")  # без консольного окна
    if not python.exists():
        python = Path(sys.executable)
    crlf = chr(13) + chr(10)
    launcher = _launcher_path()
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("@echo off" + crlf + f'cd /d "{ROOT}"' + crlf +
                        f'"{python}" -m skills.reminders check' + crlf, encoding="utf-8")
    done = subprocess.run(["schtasks", "/Create", "/F", "/TN", TASK_NAME,
                           "/SC", "MINUTE", "/MO", "1", "/TR", str(launcher)],
                          capture_output=True)
    if done.returncode:
        raise ToolError("schtasks failed: " + _console_text(done.stderr or done.stdout).strip()[-300:])
    return ("Задача '" + TASK_NAME + "' создана: напоминания проверяются каждую минуту, "
            "даже когда CLI закрыт.")


def uninstall_windows_task() -> str:
    if not is_windows():
        raise ToolError("the scheduler task is Windows-only")
    done = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME],
                          capture_output=True)
    if done.returncode:
        raise ToolError("schtasks failed: " + _console_text(done.stderr or done.stdout).strip()[-300:])
    return f"Задача '{TASK_NAME}' удалена."


def _weekdays(value: Any) -> list[int] | None:
    """Дни недели повтора (1 — понедельник); None — некорректное значение."""
    if isinstance(value, list) and value and all(type(day) is int and 1 <= day <= 7 for day in value):
        return sorted(set(value))
    return None


class CreateReminder(Tool):
    name = "create_reminder"
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "What to remind about"},
            "at": {"type": "string", "description": "Local time in ISO format, for example 2026-12-06T18:00. "
                                                    "A date alone means 09:00; a time alone means the next such time"},
            "in_minutes": {"type": "integer", "description": "Instead of at: delay in minutes"},
            "in_seconds": {"type": "integer", "description": "Instead of at: delay in seconds, "
                                                             "for example 30"},
            "every": {"type": "string", "description": f"Repeat: {', '.join(REPEATS)}; the time comes from at"},
            "weekdays": {"type": "array", "items": {"type": "integer"},
                         "description": "With every=day: ISO weekdays, 1 is Monday, 7 is Sunday"},
            "until": {"type": "string", "description": "Last date of the repeat, YYYY-MM-DD"},
        },
        "required": ["text"],
        "additionalProperties": False,
    }

    def __init__(self, db, owner: str, clock: Callable = utcnow) -> None:
        self.db, self.owner, self.clock = db, owner, clock
        now = local(clock())
        self.description = (
            "Schedule a reminder for the user: once (at or in_minutes) or repeating (every, weekdays, until). "
            f"Current local time: {now:%Y-%m-%d %H:%M}, {WEEKDAYS[now.weekday()]}. "
            "Tell the user the absolute time you scheduled."
        )

    def execute(self, text: str, at: str | None = None, in_minutes: int | None = None,
                in_seconds: int | None = None, every: str | None = None,
                weekdays: list[int] | None = None, until: str | None = None):
        text = " ".join(str(text).split())
        if not text or len(text) > 500:
            raise ToolError("text must be 1 to 500 characters long")
        if sum(given is not None for given in (at, in_minutes, in_seconds)) > 1:
            raise ToolError("pass only one of at, in_minutes, in_seconds")
        try:
            last = date.fromisoformat(until) if until else None
        except ValueError:
            raise ToolError(f"cannot parse until {until!r}: use YYYY-MM-DD") from None
        days = _weekdays(weekdays) if weekdays else None
        now = self.clock()
        if in_minutes is not None:
            if type(in_minutes) is not int or not 1 <= in_minutes <= 525_600:
                raise ToolError("in_minutes must be between 1 and 525600")
            moment = now + timedelta(minutes=in_minutes)
        elif in_seconds is not None:
            if type(in_seconds) is not int or not 1 <= in_seconds <= 86_400:
                raise ToolError("in_seconds must be between 1 and 86400")
            moment = now + timedelta(seconds=in_seconds)
        else:
            moment = parse_moment(at, now)
        if every:
            if every not in REPEATS:
                raise ToolError(f"every must be one of: {', '.join(REPEATS)}")
            if weekdays and (every != "day" or days is None):
                raise ToolError("weekdays must be numbers 1..7 and only go with every=day")
            if moment <= now:  # время уже прошло — начинаем со следующего повтора
                moment = next_occurrence(moment, every, days, last, now)
                if moment is None:
                    raise ToolError("until ends before the next occurrence")
            if every == "day" and days:  # первый раз — не раньше подходящего дня недели
                moment = roll_to_weekday(moment, days)
        else:
            if weekdays or last:
                raise ToolError("weekdays and until need every")
            if moment < now - timedelta(seconds=60):
                raise ToolError(f"{at} is in the past")
        with self.db.transaction() as conn:
            conn.executescript(SCHEMA)
            reminder = add(conn, self.owner, text, moment, every, days, last)
        return view(reminder, now)


class ListReminders(Tool):
    name = "list_reminders"
    description = "List reminders of the user: the pending ones, or all of them with include_done."
    parameters = {"type": "object", "properties": {"include_done": {"type": "boolean"}},
                  "additionalProperties": False}

    def __init__(self, db, owner: str, clock: Callable = utcnow) -> None:
        self.db, self.owner, self.clock = db, owner, clock

    def execute(self, include_done: bool = False) -> list[dict]:
        with self.db.transaction() as conn:
            conn.executescript(SCHEMA)
            return listing(conn, self.owner, include_done is True, self.clock())


class CancelReminder(Tool):
    name = "cancel_reminder"
    description = "Cancel a pending reminder by its id."
    parameters = {"type": "object", "properties": {"reminder_id": {"type": "integer"}},
                  "required": ["reminder_id"], "additionalProperties": False}

    def __init__(self, db, owner: str, clock: Callable = utcnow) -> None:
        self.db, self.owner, self.clock = db, owner, clock

    def execute(self, reminder_id: int) -> dict:
        with self.db.transaction() as conn:
            conn.executescript(SCHEMA)
            return cancel(conn, self.owner, reminder_id, self.clock())


TOOLS = (CreateReminder, ListReminders, CancelReminder)


def create_reminder_tools(db, owner: str) -> list[Tool]:
    return [tool(db, owner) for tool in TOOLS]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Напоминания")
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("add", help="добавить напоминание")
    new.add_argument("text")
    new.add_argument("--at", help="дата и время, только дата (09:00) или только время")
    new.add_argument("--in-minutes", type=int, dest="in_minutes")
    new.add_argument("--in-seconds", type=int, dest="in_seconds")
    new.add_argument("--every", choices=REPEATS)
    new.add_argument("--weekdays", help="дни недели через запятую, 1 — понедельник")
    new.add_argument("--until")
    show = commands.add_parser("list", help="список напоминаний")
    show.add_argument("--all", action="store_true")
    remove = commands.add_parser("cancel", help="отменить напоминание")
    remove.add_argument("reminder_id", type=int)
    commands.add_parser("check", help="разовая проверка наступивших напоминаний")
    service = commands.add_parser("service", help="служба планировщика Windows")
    service_group = service.add_mutually_exclusive_group(required=True)
    service_group.add_argument("--install", action="store_true")
    service_group.add_argument("--uninstall", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "check":
        scheduler = ReminderScheduler(Database(database_path()), owner_id())
        delivered = asyncio.run(scheduler.tick())
        print(json.dumps({"delivered": delivered}, ensure_ascii=False, indent=1))
        return
    if args.command == "service":
        result = install_windows_task() if args.install else uninstall_windows_task()
        print(json.dumps({"result": result}, ensure_ascii=False, indent=1))
        return
    tools = {tool.name: tool for tool in create_reminder_tools(Database(database_path()), owner_id())}
    if args.command == "add":
        days = _weekdays([int(day) for day in args.weekdays.split(",")]) if args.weekdays else None
        if args.weekdays and days is None:
            raise SystemExit("weekdays must be numbers from 1 to 7")
        result = tools["create_reminder"].execute(args.text, args.at, args.in_minutes,
                                                   args.in_seconds, args.every, days, args.until)
    elif args.command == "list":
        result = tools["list_reminders"].execute(args.all)
    else:
        result = tools["cancel_reminder"].execute(args.reminder_id)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli.run(main)
