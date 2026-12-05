import contextlib
import io
import json
import unittest
from datetime import date
from unittest.mock import patch

from core.tools.base import ToolError
from skills import tsu_schedule as t
from skills.tests.support import execute, json_reply

FACULTIES = [{"id": "f1", "name": "ФИТ"}, {"id": "f2", "name": "Биологический факультет"}]
GROUPS_F1 = [{"id": "g1", "name": "862402", "isSubgroup": False, "facultyId": "f1"},
             {"id": "g2", "name": "862401", "isSubgroup": False, "facultyId": "f1"}]
GROUPS_F2 = [{"id": "g3", "name": "011504", "isSubgroup": False, "facultyId": "f2"}]
LESSON = {
    "type": "LESSON", "lessonNumber": 1, "starts": 6300, "ends": 12000,
    "title": "Математический анализ", "lessonType": "LECTURE",
    "groups": [{"id": "g1", "name": "862402", "isSubgroup": False, "facultyId": "f1"},
               {"id": "g2", "name": "862402.1", "isSubgroup": True, "facultyId": "f1"}],
    "professor": {"id": "p1", "fullName": "Иванов Иван Иванович"},
    "audience": {"id": "a1", "name": "212", "shortName": "212",
                 "building": {"id": "b1", "name": "Главный корпус ТГУ", "address": "пр. Ленина, 36"}},
}
FREE_SLOT = {"type": "EMPTY", "lessonNumber": 2, "starts": 12600, "ends": 14400, "title": "",
             "lessonType": None, "groups": [], "professor": None, "audience": None}
GRID = {
    "grid": [
        {"date": "2026-12-08", "lessons": [LESSON, FREE_SLOT]},
        {"date": "2026-12-09", "lessons": []},
    ],
    "groups": [{"id": "g1", "name": "862402", "isSubgroup": False, "facultyId": "f1"}],
    "professors": [], "audiences": [], "hash": "x",
}
WEEK_URL = t.API + "/schedule/group?dateFrom=2026-11-30&dateTo=2026-12-06&id=g1"
TWO_DAYS_URL = t.API + "/schedule/group?dateFrom=2026-12-08&dateTo=2026-12-09&id=g1"


def fake_tsu(routes):
    calls = []

    def fetch(url):  # как настоящий http.get_json: возвращает разобранный JSON
        calls.append(url)
        if url not in routes:
            raise ToolError(f"unexpected request {url}")
        return routes[url]

    tsu = t.Tsu(fetch=fetch)
    return tsu, calls


class HelpersTest(unittest.TestCase):
    def test_clock_is_tomsk_time(self):
        # InTime отдаёт секунды от полуночи UTC: 6300 -> 08:45 в Томске
        self.assertEqual(t._clock(6300), "08:45")
        self.assertEqual(t._clock(12000), "10:20")
        self.assertEqual(t._clock(12600), "10:30")

    def test_parse_day(self):
        self.assertEqual(t.parse_day("2026-12-08"), date(2026, 12, 8))
        with self.assertRaisesRegex(ToolError, "cannot parse"):
            t.parse_day("завтра")

    def test_default_week(self):
        self.assertEqual(t.default_week(date(2026, 12, 5)), (date(2026, 11, 30), date(2026, 12, 6)))
        self.assertEqual(t.default_week(date(2026, 12, 6)), (date(2026, 11, 30), date(2026, 12, 6)))
        self.assertEqual(t.default_week(date(2026, 12, 7)), (date(2026, 12, 7), date(2026, 12, 13)))


class ViewsTest(unittest.TestCase):
    def test_lesson_view(self):
        self.assertEqual(t.lesson_view(LESSON), {
            "time": "08:45–10:20", "title": "Математический анализ", "kind": "лекция",
            "professor": "Иванов Иван Иванович", "audience": "212, Главный корпус ТГУ",
            "subgroups": ["862402.1"],
        })
        minimal = {"type": "LESSON", "starts": 6300, "ends": 12000}
        self.assertEqual(t.lesson_view(minimal), {"time": "08:45–10:20", "title": "(без названия)"})

    def test_day_view_filters_empty_slots(self):
        day = t.day_view(GRID["grid"][0])
        self.assertEqual((day["date"], day["weekday"]), ("2026-12-08", "вторник"))
        self.assertEqual([lesson["title"] for lesson in day["lessons"]], ["Математический анализ"])
        self.assertEqual(t.day_view(GRID["grid"][1])["lessons"], [])


class CacheTest(unittest.TestCase):
    def test_ttl_caches_and_expires(self):
        tsu, calls = fake_tsu({t.API + "/faculties": FACULTIES})
        self.assertEqual(t.faculties(tsu), FACULTIES)
        self.assertEqual(t.faculties(tsu), FACULTIES)
        self.assertEqual(len(calls), 1)  # второй раз — из кэша
        fresh = t.Tsu(fetch=tsu.fetch, cache=t.Cache(ttl=0))  # ttl=0: всегда протухло
        t.faculties(fresh)
        t.faculties(fresh)
        self.assertEqual(len(calls), 3)  # 1 из первой части + 2 без кэша


class GroupTest(unittest.TestCase):
    routes = {
        t.API + "/faculties": FACULTIES,
        t.API + "/faculties/f1/groups": GROUPS_F1,
        t.API + "/faculties/f2/groups": GROUPS_F2,
    }

    def test_find_group_exact_partial_and_miss(self):
        tsu, _ = fake_tsu(self.routes)
        matches, failed = t.find_group("862402", tsu)
        self.assertEqual(matches, [{"id": "g1", "name": "862402", "faculty": "ФИТ"}])
        self.assertEqual(failed, [])
        found, _ = t.find_group(" 8624 ", tsu)  # пробелы и часть номера
        self.assertEqual([g["name"] for g in found], ["862402", "862401"])
        self.assertEqual(t.find_group("99999", tsu)[0], [])
        with self.assertRaisesRegex(ToolError, "pass the group number"):
            t.find_group("", tsu)

    def test_resolve_group(self):
        tsu, _ = fake_tsu(self.routes)
        with patch("skills.tsu_schedule.setting", return_value="g1"):
            self.assertEqual(t.resolve_group(None, tsu), ("g1", None))  # группа владельца
        self.assertEqual(t.resolve_group("862402", tsu), ("g1", "862402"))
        with self.assertRaisesRegex(ToolError, "several groups match"):
            t.resolve_group("8624", tsu)
        with self.assertRaisesRegex(ToolError, "not found"):
            t.resolve_group("99999", tsu)
        with patch("skills.tsu_schedule.setting", return_value=None):
            with self.assertRaisesRegex(ToolError, "TSU_GROUP_ID is not set"):
                t.resolve_group(None, tsu)


class ScheduleTest(unittest.TestCase):
    def test_schedule_view(self):
        tsu, calls = fake_tsu({TWO_DAYS_URL: GRID})
        result = t.schedule_view("g1", "862402", date(2026, 12, 8), date(2026, 12, 9), tsu)
        self.assertEqual(result["group"], "862402")
        self.assertEqual(len(result["days"]), 2)
        url = calls[0]
        self.assertIn("dateFrom=2026-12-08", url)
        self.assertIn("id=g1", url)

    def test_owner_group_name_from_participants(self):
        tsu, _ = fake_tsu({TWO_DAYS_URL: GRID})
        result = t.schedule_view("g1", None, date(2026, 12, 8), date(2026, 12, 9), tsu)
        self.assertEqual(result["group"], "862402")  # имя взято из data["groups"]

    def test_unexpected_response(self):
        tsu, _ = fake_tsu({TWO_DAYS_URL: {"error": "boom"}})
        with self.assertRaisesRegex(ToolError, "no grid"):
            t.schedule_view("g1", None, date(2026, 12, 8), date(2026, 12, 9), tsu)


class ToolsTest(unittest.TestCase):
    routes = {
        **GroupTest.routes,
        WEEK_URL: GRID,
        TWO_DAYS_URL: GRID,
    }

    def test_default_range_is_current_week(self):
        tsu, calls = fake_tsu(self.routes)
        with patch("skills.tsu_schedule.setting", return_value="g1"):
            result = execute(t.TsuSchedule(tsu))
        self.assertEqual(result["group"], "862402")
        self.assertIn(WEEK_URL, calls)
        self.assertEqual(len(calls), 1)  # расписание из кэша не перезапрашивается

    def test_explicit_range_and_group(self):
        tsu, calls = fake_tsu(self.routes)
        result = execute(t.TsuSchedule(tsu), date_from="2026-12-08", date_to="2026-12-09", group="862402")
        self.assertEqual(result["from"], "2026-12-08")
        self.assertEqual([day["weekday"] for day in result["days"]], ["вторник", "среда"])
        self.assertIn(TWO_DAYS_URL, calls)

    def test_argument_errors(self):
        tsu, _ = fake_tsu(self.routes)
        for kwargs, message in (
            ({"date_to": "2026-12-08"}, "pass date_from"),
            ({"date_from": "2026-12-09", "date_to": "2026-12-08"}, "after date_to"),
            ({"date_from": "мама"}, "cannot parse"),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertRegex(execute(t.TsuSchedule(tsu), **kwargs), message)

    def test_find_group_tool(self):
        tsu, _ = fake_tsu(self.routes)
        result = execute(t.TsuFindGroup(tsu), number="862402")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["groups"][0]["faculty"], "ФИТ")


class CommandLineTest(unittest.TestCase):
    routes = ToolsTest.routes

    def run_main(self, argv):
        out = io.StringIO()
        with patch("skills.tsu_schedule.http.get_json", side_effect=lambda url: self.routes[url]), \
             patch("skills.tsu_schedule.setting", return_value="g1"), \
             contextlib.redirect_stdout(out):
            t.main(argv)
        return out.getvalue()

    def test_schedule_and_find(self):
        report = self.run_main(["schedule", "2026-12-08", "2026-12-09"])
        self.assertIn("Математический анализ", report)
        self.assertIn('"862402"', report)
        found = self.run_main(["find", "0115"])
        self.assertIn("Биологический факультет", found)
        self.assertIn('"011504"', found)


if __name__ == "__main__":
    unittest.main()
