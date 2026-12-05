"""Расписание ТГУ из системы InTime (только чтение): пары группы по дням и поиск групп.

API открытый, без авторизации: https://intime.tsu.ru/api/web/v1. Группа владельца
задаётся TSU_GROUP_ID в .env; tsu_find_group находит группу по номеру, чтобы
посмотреть чужое расписание. Время пар InTime отдаёт в секундах от полуночи UTC,
Томск живёт в +07 без перехода на летнее время. Ответы кэшируются на 10 минут.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import date, datetime, timedelta, timezone

from concurrent.futures import ThreadPoolExecutor

from core.tools.base import Tool, ToolError
from shared.config import setting
from skills import cli, http
from skills.reminders import WEEKDAYS

API = "https://intime.tsu.ru/api/web/v1"
TOMSK = timezone(timedelta(hours=7))
KINDS = {"LECTURE": "лекция", "SEMINAR": "семинар", "PRACTICE": "практика", "LABORATORY": "лабораторная работа"}


class Cache:
    """Кэш с TTL: расписание и справочники InTime меняются редко."""

    def __init__(self, ttl: float = 600) -> None:
        self.ttl, self.entries = ttl, {}

    def get(self, key: str):
        stamp, value = self.entries.get(key, (0.0, None))
        return value if time.time() - stamp < self.ttl else None

    def put(self, key: str, value) -> None:
        self.entries[key] = (time.time(), value)


class Tsu:
    """Общий для инструментов доступ к InTime: транспорт и кэш."""

    def __init__(self, fetch=None, cache: Cache | None = None) -> None:
        self.fetch = fetch or http.get_json
        self.cache = cache or Cache()

    def load(self, path: str, params: dict | None = None):
        url = http.with_query(API + path, params)
        data = self.cache.get(url)
        if data is None:
            data = self.fetch(url)
            self.cache.put(url, data)
        return data


def _clock(seconds: int) -> str:
    """Секунды от полуночи UTC -> время пары по Томску, «08:45»."""
    moment = datetime(2000, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.astimezone(TOMSK).strftime("%H:%M")


def parse_day(value: str) -> date:
    try:
        return date.fromisoformat(" ".join(str(value).split()))
    except ValueError:
        raise ToolError(f"cannot parse the date {value!r}: use YYYY-MM-DD, for example 2026-12-08") from None


def default_week(today: date) -> tuple[date, date]:
    """Текущая неделя: от понедельника до воскресенья."""
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


def faculties(tsu: Tsu) -> list[dict]:
    return tsu.load("/faculties") or []


def groups_of(faculty_id: str, tsu: Tsu) -> list[dict]:
    return tsu.load(f"/faculties/{faculty_id}/groups") or []


def groups_all(tsu: Tsu) -> tuple[dict[str, list[dict]], list[str]]:
    """Группы всех факультетов параллельно; сбойный запрос повторяется, потом факультет пропускается."""
    faculty_list = faculties(tsu)
    collected, failed = {}, []
    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = {faculty["id"]: pool.submit(groups_of, faculty["id"], tsu) for faculty in faculty_list}
        for faculty_id, task in tasks.items():
            try:
                collected[faculty_id] = task.result(timeout=90)
            except Exception:
                try:
                    collected[faculty_id] = pool.submit(groups_of, faculty_id, tsu).result(timeout=90)
                except Exception:
                    failed.append(faculty_id)
                    collected[faculty_id] = []
    return collected, failed


def find_group(number: str, tsu: Tsu) -> tuple[list[dict], list[str]]:
    """Группы, в чьём номере встречается строка: {id, name, faculty}, максимум 10; и сбойные факультеты."""
    number = " ".join(str(number or "").split()).lower()
    if not number:
        raise ToolError("pass the group number, for example 862402")
    matches = []
    seen: set[str] = set()  # одна группа числится в нескольких программах — id совпадают
    all_groups, failed = groups_all(tsu)
    for faculty in faculties(tsu):  # уже в кэше после groups_all — сетевых запросов не будет
        for group in all_groups.get(faculty["id"], []):
            name = group["name"].replace(" ", "").lower()
            if (number == name or number in name) and group["id"] not in seen:
                seen.add(group["id"])
                matches.append({"id": group["id"], "name": group["name"], "faculty": faculty["name"]})
            if len(matches) >= 10:
                return matches, failed
    return matches, failed


def resolve_group(group: str | None, tsu: Tsu) -> tuple[str, str | None]:
    """Id и название группы: заданная по номеру или группа владельца из TSU_GROUP_ID."""
    if not group:
        default = setting("TSU_GROUP_ID")
        if not default:
            raise ToolError("TSU_GROUP_ID is not set: pass the group number or set it in .env")
        return default, None
    matches, _ = find_group(group, tsu)
    if not matches:
        raise ToolError(f"group {group!r} is not found in any faculty")
    if len(matches) > 1:
        offered = ", ".join(f"{m['name']} ({m['faculty']})" for m in matches)
        raise ToolError(f"several groups match {group!r}: {offered}")
    return matches[0]["id"], matches[0]["name"]


def schedule(group_id: str, date_from: str, date_to: str, tsu: Tsu) -> dict:
    data = tsu.load("/schedule/group", {"dateFrom": date_from, "dateTo": date_to, "id": group_id})
    if not isinstance(data, dict) or "grid" not in data:
        raise ToolError("unexpected InTime response: no grid")
    return data


def audience_text(audience: dict | None) -> str | None:
    if not audience:
        return None
    parts = [audience.get("name") or audience.get("shortName")]
    building = audience.get("building") or {}
    if building.get("name"):
        parts.append(building["name"])
    return ", ".join(part for part in parts if part)


def lesson_view(lesson: dict) -> dict:
    view = {
        "time": f"{_clock(lesson['starts'])}–{_clock(lesson['ends'])}",
        "title": lesson.get("title") or "(без названия)",
        "kind": KINDS.get(lesson.get("lessonType"), lesson.get("lessonType")),
        "professor": (lesson.get("professor") or {}).get("fullName"),
        "audience": audience_text(lesson.get("audience")),
        "subgroups": [g["name"] for g in lesson.get("groups", []) if g.get("isSubgroup")],
    }
    return {key: value for key, value in view.items() if value}


def day_view(entry: dict) -> dict:
    day = date.fromisoformat(entry["date"])
    lessons = [lesson_view(lesson) for lesson in entry.get("lessons", [])
               if lesson.get("type") == "LESSON"]
    return {"date": entry["date"], "weekday": WEEKDAYS[day.weekday()], "lessons": lessons}


def schedule_view(group_id: str, group_name: str | None, start: date, finish: date, tsu: Tsu) -> dict:
    data = schedule(group_id, start.isoformat(), finish.isoformat(), tsu)
    if group_name is None:  # группа владельца: имя берём из участников пары
        participants = data.get("groups") or []
        group_name = participants[0].get("name") if participants else group_id
    return {
        "group": group_name,
        "from": start.isoformat(),
        "to": finish.isoformat(),
        "days": [day_view(entry) for entry in data["grid"]],
    }


class TsuSchedule(Tool):
    name = "tsu_schedule"
    parameters = {
        "type": "object",
        "properties": {
            "date_from": {"type": "string", "description": "First day YYYY-MM-DD; "
                                                          "default: Monday of the current week"},
            "date_to": {"type": "string", "description": "Last day inclusive YYYY-MM-DD; "
                                                        "default: Sunday (or the same day if date_from is set)"},
            "group": {"type": "string", "description": "Group number like 862402; default is the "
                                                      "owner's group from TSU_GROUP_ID"},
        },
        "additionalProperties": False,
    }

    def __init__(self, tsu: Tsu | None = None) -> None:
        self.tsu = tsu or Tsu()
        today = date.today()
        self.description = (f"Read-only class schedule of a TSU student group from InTime "
                            f"(intime.tsu.ru): day by day, with times, rooms and professors. "
                            f"Today is {today.isoformat()}, {WEEKDAYS[today.weekday()]}.")

    def execute(self, date_from: str | None = None, date_to: str | None = None,
                group: str | None = None) -> dict:
        if date_to and not date_from:
            raise ToolError("pass date_from as well")
        week_start, week_end = default_week(date.today())
        start = parse_day(date_from) if date_from else week_start
        finish = parse_day(date_to) if date_to else (start if date_from else week_end)
        if start > finish:
            raise ToolError("date_from is after date_to")
        group_id, group_name = resolve_group(group, self.tsu)
        return schedule_view(group_id, group_name, start, finish, self.tsu)


class TsuFindGroup(Tool):
    name = "tsu_find_group"
    description = "Find a TSU group by its number across all faculties; returns the group id for tsu_schedule."
    parameters = {"type": "object", "properties": {"number": {"type": "string"}},
                  "required": ["number"], "additionalProperties": False}

    def __init__(self, tsu: Tsu | None = None) -> None:
        self.tsu = tsu or Tsu()

    def execute(self, number: str) -> dict:
        matches, failed = find_group(number, self.tsu)
        result = {"query": number, "count": len(matches), "groups": matches}
        if failed:
            result["note"] = f"{len(failed)} faculties were unavailable: the search may be incomplete"
        return result


TOOLS = (TsuSchedule, TsuFindGroup)


def create_tsu_tools(tsu: Tsu | None = None) -> list[Tool]:
    return [tool(tsu or Tsu()) for tool in TOOLS]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Расписание ТГУ (InTime)")
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("schedule", help="расписание группы владельца")
    show.add_argument("date_from", nargs="?", help="начало, YYYY-MM-DD (по умолчанию текущая неделя)")
    show.add_argument("date_to", nargs="?", help="конец включительно, YYYY-MM-DD")
    find = commands.add_parser("find", help="найти группу по номеру")
    find.add_argument("number")
    args = parser.parse_args(argv)
    tsu = Tsu()
    if args.command == "find":
        result = TsuFindGroup(tsu).execute(args.number)
    else:
        result = TsuSchedule(tsu).execute(args.date_from or None, args.date_to or None)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli.run(main)
