import asyncio
import base64
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.tools.base import ToolError
from shared.db import Database
from skills import reminders as r
from skills.tests.support import execute, json_reply, scripted

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def wall(*parts):
    """Наивное локальное время — в UTC (тесты не зависят от пояса машины)."""
    return r.to_utc(datetime(*parts))


def wall_date(day, hour=9, minute=0):
    return r.to_utc(datetime.combine(day, time(hour, minute)))


class TimeTest(unittest.TestCase):
    def test_parse_moment(self):
        soon = r.local(NOW) + timedelta(hours=1)
        for value in (soon.strftime("%Y-%m-%dT%H:%M"), soon.strftime("%Y-%m-%d %H:%M")):
            self.assertEqual(r.parse_moment(value, NOW), soon.astimezone(timezone.utc))
        tomorrow = (r.local(NOW) + timedelta(days=1)).date()
        self.assertEqual(r.parse_moment(tomorrow.isoformat(), NOW), wall_date(tomorrow))
        self.assertEqual(r.parse_moment("2026-12-06T18:00+07:00", NOW),
                         datetime(2026, 12, 6, 18, tzinfo=timezone(timedelta(hours=7))))
        late = r.local(NOW).replace(hour=23, minute=59, second=0, microsecond=0)
        expected = late if late > r.local(NOW) else late + timedelta(days=1)
        self.assertEqual(r.parse_moment("23:59", NOW), expected.astimezone(timezone.utc))
        yesterday = (r.local(NOW) - timedelta(days=1)).date().isoformat()
        for bad, message in ((None, "pass the time"), ("завтра", "cannot parse"), (yesterday, "already past")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ToolError, message):
                r.parse_moment(bad, NOW)

    def test_describe(self):
        base = r.local(NOW).replace(minute=0)
        self.assertEqual(r.describe(base.astimezone(timezone.utc), NOW), f"сегодня в {base:%H}:00")
        self.assertEqual(r.describe((base + timedelta(days=1)).astimezone(timezone.utc), NOW), f"завтра в {base:%H}:00")
        self.assertEqual(r.describe(wall(2026, 12, 8, 12, 30), NOW), "вторник, 8 декабря в 12:30")
        self.assertEqual(r.describe(wall(2027, 1, 1, 0, 5), NOW), "пятница, 1 января 2027 в 00:05")

    def test_next_occurrence(self):
        now_local = r.local(NOW)
        day = now_local.date() if now_local.time() < time(9, 0) else now_local.date() + timedelta(days=1)
        friday = wall_date(datetime(2026, 12, 4))
        self.assertEqual(r.next_occurrence(friday, "day", None, None, NOW), wall_date(day))
        weekdays = day
        while weekdays.isoweekday() > 5:
            weekdays += timedelta(days=1)
        self.assertEqual(r.next_occurrence(friday, "day", [1, 2, 3, 4, 5], None, NOW), wall_date(weekdays))
        self.assertEqual(r.next_occurrence(friday, "week", None, None, NOW), wall_date(datetime(2026, 12, 11)))
        self.assertEqual(r.next_occurrence(wall_date(datetime(2027, 1, 31)), "month", None, None, NOW),
                         wall_date(datetime(2027, 2, 28)))
        self.assertIsNone(r.next_occurrence(friday, "day", None, datetime(2026, 12, 4).date(), NOW))
        self.assertEqual(r.next_occurrence(friday, "day", None, datetime(2026, 12, 31).date(), NOW), wall_date(day))
        # повтор, пропущенный на несколько дней, продолжается со следующего будущего раза
        self.assertEqual(r.next_occurrence(wall_date(datetime(2026, 11, 30)), "day", None, None, NOW), wall_date(day))


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")
        with self.db.transaction() as conn:
            conn.executescript(r.SCHEMA)

    def test_add_list_cancel_and_isolation(self):
        moment = wall(2026, 12, 6, 18, 0)
        once = {"id": 1, "text": "Позвонить", "at": "2026-12-06 18:00", "when": "завтра в 18:00",
                "repeat": None, "until": None, "status": "pending"}
        with self.db.transaction() as conn:
            self.assertEqual(r.view(r.add(conn, "42", "Позвонить", moment), NOW), once)
            r.add(conn, "42", "Таблетки", moment, "day", [5, 1, 3], date(2027, 1, 31))
            r.add(conn, "other", "Чужое", moment)
            self.assertEqual(r.listing(conn, "42", now=NOW), [once, dict(
                once, id=2, text="Таблетки", repeat="каждый день (понедельник, среда, пятница)", until="2027-01-31")])
            self.assertEqual(len(r.listing(conn, "other", now=NOW)), 1)
            self.assertEqual(r.cancel(conn, "42", 1, NOW)["status"], "cancelled")
            self.assertEqual([item["id"] for item in r.listing(conn, "42", now=NOW)], [2])
            self.assertEqual([item["status"] for item in r.listing(conn, "42", True, NOW)], ["pending", "cancelled"])
            for owner, reminder_id, message in (("42", 1, "already cancelled"), ("other", 2, "does not exist"), ("42", 9, "does not exist")):
                with self.subTest(owner=owner, reminder_id=reminder_id), self.assertRaisesRegex(ToolError, message):
                    r.cancel(conn, owner, reminder_id, NOW)


class QueueTest(unittest.TestCase):
    """Забор напоминаний из базы: заявки, повторы, брошенные заявки, лимит попыток."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")
        with self.db.transaction() as conn:
            conn.executescript(r.SCHEMA)

    def test_claim_complete_and_repeat(self):
        now = r.utcnow()
        with self.db.transaction() as conn:
            once = r.add(conn, "42", "Раз", now - timedelta(seconds=2))
            daily = r.add(conn, "42", "Повтор", now - timedelta(seconds=1), "day")
            future = r.add(conn, "42", "Будущее", now + timedelta(hours=1))
            taken = r.claim(conn, "42", now)
            self.assertEqual([row["id"] for row in taken], [once["id"], daily["id"]])
            self.assertEqual(r.claim(conn, "42", now), [])  # уже забрано
            r.complete(conn, "42", once["id"], now)
            r.complete(conn, "42", daily["id"], now)
            self.assertEqual(r.one(conn, "42", once["id"])["status"], "done")
            shifted = r.one(conn, "42", daily["id"])
            self.assertEqual(shifted["status"], "pending")
            self.assertIsNone(shifted["claimed_at"])
            self.assertGreater(datetime.fromisoformat(shifted["due_at"]), now)
            self.assertEqual([item["id"] for item in r.listing(conn, "42", now=now)], [future["id"], daily["id"]])

    def test_repeat_with_until_ends_done(self):
        with self.db.transaction() as conn:
            row = r.add(conn, "42", "Заканчивается", r.utcnow() - timedelta(seconds=1), "day", None, date.today())
            (taken,) = r.claim(conn, "42", r.utcnow())
            r.complete(conn, "42", taken["id"], r.utcnow())
            self.assertEqual(r.one(conn, "42", row["id"])["status"], "done")

    def test_release_and_max_attempts(self):
        with self.db.transaction() as conn:
            row = r.add(conn, "42", "Падает", r.utcnow() - timedelta(seconds=1))
        for _ in range(r.MAX_ATTEMPTS):
            with self.db.transaction() as conn:
                (taken,) = r.claim(conn, "42", r.utcnow())
                self.assertEqual(taken["id"], row["id"])
                r.release(conn, "42", row["id"])
        with self.db.transaction() as conn:
            self.assertEqual(r.one(conn, "42", row["id"])["attempts"], r.MAX_ATTEMPTS)
            self.assertEqual(r.claim(conn, "42", r.utcnow()), [])  # попытки кончились
            self.assertEqual(r.one(conn, "42", row["id"])["status"], "failed")

    def test_stale_claim_is_recovered(self):
        with self.db.transaction() as conn:
            row = r.add(conn, "42", "Брошено", r.utcnow() - timedelta(seconds=1))
            now = r.utcnow()
            self.assertEqual(len(r.claim(conn, "42", now)), 1)
            later = now + timedelta(seconds=r.STALE_CLAIM_SECONDS + 1)
            taken = r.claim(conn, "42", later)
            self.assertEqual([item["id"] for item in taken], [row["id"]])
            self.assertEqual(taken[0]["attempts"], 1)  # брошенная заявка считается попыткой

    def test_message_marks_missed(self):
        now = r.utcnow()
        late = {"due_at": (now - timedelta(hours=2)).isoformat(), "text": "Лекарство"}
        self.assertIn("пропущено", r.message_for(late, now))
        fresh = {"due_at": (now - timedelta(minutes=5)).isoformat(), "text": "Лекарство"}
        self.assertEqual(r.message_for(fresh, now), "Напоминание: Лекарство")


def recording_sink():
    """Приёмник, запоминающий сообщения; для проверок планировщика."""
    messages = []

    async def sink(message: str) -> None:
        messages.append(message)

    return sink, messages


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")

    def test_tick_delivers_and_reschedules(self):
        sink, messages = recording_sink()
        scheduler = r.ReminderScheduler(self.db, "42", sink=sink)
        now = r.utcnow()
        with self.db.transaction() as conn:
            conn.executescript(r.SCHEMA)
            once = r.add(conn, "42", "Раз", now - timedelta(seconds=2))
            daily = r.add(conn, "42", "Повтор", now - timedelta(seconds=1), "day")
            r.add(conn, "42", "Потом", now + timedelta(hours=1))
        sent = asyncio.run(scheduler.tick())
        self.assertEqual(messages, ["Напоминание: Раз", "Напоминание: Повтор"])
        self.assertEqual(len(sent), 2)
        with self.db.transaction() as conn:
            self.assertEqual(r.one(conn, "42", once["id"])["status"], "done")
            shifted = r.one(conn, "42", daily["id"])
            self.assertEqual(shifted["status"], "pending")
            self.assertGreater(datetime.fromisoformat(shifted["due_at"]), r.utcnow())
        self.assertEqual(asyncio.run(scheduler.tick()), [])
        self.assertEqual(messages, ["Напоминание: Раз", "Напоминание: Повтор"])

    def test_tick_retries_then_fails(self):
        class Broken:
            async def __call__(self, message: str) -> None:
                raise RuntimeError("delivery is down")

        scheduler = r.ReminderScheduler(self.db, "42", sink=Broken())
        with self.db.transaction() as conn:
            conn.executescript(r.SCHEMA)
            row = r.add(conn, "42", "Не уйдёт", r.utcnow() - timedelta(seconds=1))
        for _ in range(r.MAX_ATTEMPTS):
            asyncio.run(scheduler.tick())
        with self.db.transaction() as conn:
            current = r.one(conn, "42", row["id"])
            self.assertEqual((current["status"], current["attempts"]), ("pending", r.MAX_ATTEMPTS))
        self.assertEqual(asyncio.run(scheduler.tick()), [])
        with self.db.transaction() as conn:
            self.assertEqual(r.one(conn, "42", row["id"])["status"], "failed")

    def test_start_runs_in_background_and_stop_cancels(self):
        async def scenario():
            sink, messages = recording_sink()
            scheduler = r.ReminderScheduler(self.db, "42", sink=sink, interval=0.05)
            scheduler.start()
            with self.db.transaction() as conn:
                r.add(conn, "42", "Из цикла", r.utcnow() - timedelta(seconds=1))
            for _ in range(40):
                if messages:
                    break
                await asyncio.sleep(0.05)
            await scheduler.stop()
            return messages

        self.assertEqual(asyncio.run(scenario()), ["Напоминание: Из цикла"])


class SinkTest(unittest.TestCase):
    def test_telegram_sink_sends_message(self):
        fetch, calls = scripted(json_reply({"ok": True}))
        asyncio.run(r.TelegramSink("TOKEN", "4242", fetch=fetch)("Привет"))
        method, url, options = calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("api.telegram.org/botTOKEN/sendMessage", url)
        self.assertEqual(options["body"], {"chat_id": "4242", "text": "Привет"})

    def test_telegram_sink_reports_rejection(self):
        fetch, _ = scripted(json_reply({"ok": False, "description": "chat not found"}))
        with self.assertRaisesRegex(ToolError, "did not accept"):
            asyncio.run(r.TelegramSink("TOKEN", "4242", fetch=fetch)("Привет"))

    def test_default_sink(self):
        with patch("skills.reminders.setting", return_value="BOT"):
            self.assertIsInstance(r.default_sink("4242"), r.TelegramSink)
            sink = r.default_sink("user-42")  # не число — в Telegram не уйдёт
            self.assertIsInstance(sink, (r.WindowsToastSink, r.ConsoleSink))
            self.assertNotIsInstance(sink, r.TelegramSink)
        with patch("skills.reminders.setting", return_value=None), \
             patch("skills.reminders.is_windows", return_value=False):
            self.assertIsInstance(r.default_sink("4242"), r.ConsoleSink)
        with patch("skills.reminders.setting", return_value=None), \
             patch("skills.reminders.is_windows", return_value=True):
            self.assertIsInstance(r.default_sink("4242"), r.WindowsToastSink)


class WindowsToastTest(unittest.TestCase):
    def test_show_encodes_script_and_escapes_xml(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with patch("skills.reminders.subprocess.run", return_value=done) as run:
            r.WindowsToastSink._show("Позвонить <маме> & 'выйти'")
            args = run.call_args[0][0]
            self.assertEqual(args[:3], ["powershell", "-NoProfile", "-NonInteractive"])
            script = base64.b64decode(args[4]).decode("utf-16-le")
            self.assertIn("ToastText02", script)
            self.assertIn("Позвонить &lt;маме&gt; &amp; &apos;выйти&apos;", script)

    def test_failure_raises_delivery_error(self):
        done = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"boom")
        with patch("skills.reminders.subprocess.run", return_value=done):
            with self.assertRaisesRegex(ToolError, "boom"):
                r.WindowsToastSink._show("x")  # недоставка: планировщик вернёт в очередь

    def test_success_is_quiet(self):
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("skills.reminders.subprocess.run", return_value=done):
            r.WindowsToastSink._show("x")  # не бросает


class ToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")
        self.tools = r.create_reminder_tools(self.db, "42")

    def test_create_list_cancel(self):
        made = execute(self.tools, "create_reminder", text="Проверка", in_minutes=90)
        self.assertEqual((made["text"], made["status"]), ("Проверка", "pending"))
        self.assertGreater(made["at"], r.local(r.utcnow()).strftime("%Y-%m-%d %H:%M"))
        self.assertEqual(execute(self.tools, "list_reminders")[0]["text"], "Проверка")
        self.assertEqual(execute(self.tools, "cancel_reminder", reminder_id=made["id"])["status"], "cancelled")
        self.assertEqual(execute(self.tools, "list_reminders"), [])
        self.assertEqual(execute(self.tools, "list_reminders", include_done=True)[0]["status"], "cancelled")

    def test_seconds_delay(self):
        made = execute(self.tools, "create_reminder", text="Через полминуты", in_seconds=30)
        self.assertEqual(made["status"], "pending")
        # нет ошибок на кириллице и на самой идее секунд

    def test_repeat_started_from_a_past_moment(self):
        past = (r.local(r.utcnow()) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        made = execute(self.tools, "create_reminder", text="Будни", at=past, every="day", weekdays=[1, 2, 3, 4, 5])
        self.assertEqual(made["status"], "pending")
        self.assertIn("понедельник", made["repeat"])
        self.assertGreater(made["at"], past)  # первый раз — в будущем, в рабочий день

    def test_validation_errors(self):
        cases = (
            ({"text": "   "}, "1 to 500"),
            ({"text": "x" * 501}, "1 to 500"),
            ({"text": "x", "at": "2020-01-01T10:00"}, "in the past"),
            ({"text": "x", "at": "2026-13-40T10:00"}, "cannot parse"),
            ({"text": "x", "in_minutes": 0}, "between 1 and 525600"),
            ({"text": "x", "in_minutes": True}, "must be of type integer"),  # bool отсекает реестр
            ({"text": "x", "in_minutes": 5, "at": "2099-01-01T10:00"}, "only one of"),
            ({"text": "x", "in_seconds": 30, "in_minutes": 5}, "only one of"),
            ({"text": "x", "in_seconds": 0}, "between 1 and 86400"),
            ({"text": "x", "in_seconds": True}, "must be of type integer"),
            ({"text": "x", "at": "2099-01-01T10:00", "every": "год"}, "one of"),
            ({"text": "x", "at": "2099-01-01T10:00", "every": "day", "weekdays": [0, 9]}, "1..7"),
            ({"text": "x", "at": "2099-01-01T10:00", "every": "week", "weekdays": [1]}, "1..7"),
            ({"text": "x", "at": "2099-01-01T10:00", "weekdays": [1]}, "need every"),
            ({"text": "x", "at": "2099-01-01T10:00", "until": "2099-01-02"}, "need every"),
            ({"text": "x", "at": "2099-01-01T10:00", "every": "day", "until": "завтра"}, "YYYY-MM-DD"),
        )
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs):  # реестр возвращает ошибку строкой, не бросает
                self.assertRegex(execute(self.tools, "create_reminder", **kwargs), message)


class CheckServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")
        self.patches = [patch("skills.reminders.Database", lambda path: self.db),
                        patch("skills.reminders.database_path", return_value=Path("unused")),
                        patch("skills.reminders.owner_id", return_value="42")]

    def test_check_delivers_and_reschedules(self):
        now = r.utcnow()
        with self.db.transaction() as conn:
            conn.executescript(r.SCHEMA)
            once = r.add(conn, "42", "Раз", now - timedelta(seconds=10))
            daily = r.add(conn, "42", "Повтор", now - timedelta(seconds=10), "day")
        with contextlib.ExitStack() as stack:
            for item in self.patches:
                stack.enter_context(item)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            r.main(["check"])
        with self.db.transaction() as conn:
            self.assertEqual(r.one(conn, "42", once["id"])["status"], "done")
            daily_row = r.one(conn, "42", daily["id"])
            self.assertEqual(daily_row["status"], "pending")
            self.assertGreater(datetime.fromisoformat(daily_row["due_at"]), r.utcnow())
        # очередь пуста: второй check ничего не доставляет
        with contextlib.ExitStack() as stack:
            for item in self.patches:
                stack.enter_context(item)
            out = io.StringIO()
            stack.enter_context(contextlib.redirect_stdout(out))
            r.main(["check"])
            self.assertIn("[]", out.getvalue())

    def test_service_install_and_uninstall(self):
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("skills.reminders.subprocess.run", return_value=done) as run,              patch("skills.reminders.is_windows", return_value=True),              contextlib.ExitStack() as stack:
            for item in self.patches:
                stack.enter_context(item)
            r.main(["service", "--install"])
            create = run.call_args[0][0]
            self.assertEqual(create[4], r.TASK_NAME)
            self.assertEqual(create[create.index("/SC"):create.index("/SC") + 2], ["/SC", "MINUTE"])
            launcher = Path(create[create.index("/TR") + 1])
            self.assertIn("skills.reminders check", launcher.read_text(encoding="utf-8"))
            self.addCleanup(launcher.unlink, missing_ok=True)
            r.main(["service", "--uninstall"])
            self.assertEqual(run.call_args[0][0][:3], ["schtasks", "/Delete", "/F"])

    def test_service_refused_off_windows(self):
        with patch("skills.reminders.is_windows", return_value=False),              contextlib.ExitStack() as stack:
            for item in self.patches:
                stack.enter_context(item)
            with self.assertRaises(ToolError):
                r.main(["service", "--install"])


class CommandLineTest(unittest.TestCase):
    def test_add_list_cancel(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "state.sqlite3")
        with patch("skills.reminders.Database", lambda path: self.db), \
             patch("skills.reminders.database_path", return_value=Path("unused")), \
             patch("skills.reminders.owner_id", return_value="42"), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            r.main(["add", "Из консоли", "--in-minutes", "30"])
            r.main(["list"])
            r.main(["cancel", "1"])
            r.main(["list", "--all"])
        self.assertIn("Из консоли", out.getvalue())
        self.assertIn('"cancelled"', out.getvalue())


if __name__ == "__main__":
    unittest.main()
