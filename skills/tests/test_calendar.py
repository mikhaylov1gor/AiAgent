import io
import json
import re
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core.tools.base import ToolError
from skills import calendar as c
from skills import http
from skills.tests.support import api, execute, json_reply, reply, scripted
from skills.tests.test_http import free_port

ITEM = {
    "id": "evt1", "summary": "Встреча",
    "start": {"dateTime": "2026-12-08T18:00:00+07:00"},
    "end": {"dateTime": "2026-12-08T19:30:00+07:00"},
    "location": "онлайн", "htmlLink": "https://calendar.google.com/x",
}
ALLDAY = {"id": "evt2", "summary": "Отпуск", "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"}}


class TokenStoreTest(unittest.TestCase):
    def test_roundtrip_and_missing_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = c.TokenStore(Path(tmp.name) / "nested" / "token.json")
        self.assertEqual(store.load(), {})
        store.save({"access_token": "AT", "expires_at": 1})
        self.assertEqual(store.load(), {"access_token": "AT", "expires_at": 1})
        (Path(tmp.name) / "broken.json").write_text("{oops", encoding="utf-8")
        self.assertEqual(c.TokenStore(Path(tmp.name) / "broken.json").load(), {})


class AuthorizeTest(unittest.TestCase):
    def test_browser_flow_exchanges_code_for_tokens(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "token.json"
        fetch, calls = scripted_token_reply()
        result = {}
        port = free_port()

        def run():
            try:
                result["tokens"] = c.authorize("ID", "SECRET", c.TokenStore(path), open_browser=False,
                                               fetch=fetch, port=port)
            except BaseException as exc:  # поток: сохраняем и проверим в главном
                result["error"] = exc

        thread = threading.Thread(target=run)
        with redirect_stdout(io.StringIO()):
            thread.start()
            page = None
            deadline = time.time() + 5
            while time.time() < deadline:  # сервер поднимается асинхронно
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/?code=TESTCODE&scope=calendar",
                                                timeout=1) as response:
                        page = response.read().decode("utf-8")
                    break
                except OSError:
                    time.sleep(0.05)
            thread.join(5)
        self.assertNotIn("error", result, result.get("error"))
        self.assertIn("Токен получен", page)
        tokens = result["tokens"]
        self.assertEqual(tokens["access_token"], "AT")
        self.assertGreater(tokens["expires_at"], time.time())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["refresh_token"], "RT")
        method, url, options = calls[0]
        self.assertEqual((method, url), ("POST", c.TOKEN_URL))
        self.assertIn("code=TESTCODE", options["body"])
        self.assertIn("grant_type=authorization_code", options["body"])
        self.assertIn("client_secret=SECRET", options["body"])

    def test_requires_credentials(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ToolError, "GOOGLE_CLIENT_ID"):
                c.authorize("", "", c.TokenStore(Path("unused.json")))


def scripted_token_reply():
    return scripted(json_reply({"access_token": "AT", "refresh_token": "RT",
                                "expires_in": 3600, "scope": "https://www.googleapis.com/auth/calendar.events"}))


class CalendarTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "token.json"

    def store(self, **tokens):
        store = c.TokenStore(self.path)
        store.save({"access_token": "AT", "refresh_token": "RT",
                    "expires_at": time.time() + 1000, **tokens})
        return store

    def test_refreshes_expired_token(self):
        self.store(expires_at=time.time() - 10)
        fetch, calls = api(("POST", "/token", json_reply({"access_token": "NEW", "expires_in": 3600})),
                           ("GET", "/calendar/v3/calendars/primary/events", json_reply({"items": []})))
        calendar = c.Calendar("ID", "S", c.TokenStore(self.path), fetch)
        self.assertEqual(calendar.call("GET", "/calendars/primary/events", params={"q": "x"}), {"items": []})
        refresh, get = calls
        self.assertEqual((refresh[0], refresh[1]), ("POST", "/token"))
        self.assertIn("refresh_token=RT", refresh[4])
        self.assertIn("grant_type=refresh_token", refresh[4])
        self.assertEqual(get[3]["Authorization"], "Bearer NEW")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["access_token"], "NEW")

    def test_without_token(self):
        calendar = c.Calendar("ID", "S", c.TokenStore(self.path), fetch=lambda *a, **k: None)
        with self.assertRaisesRegex(ToolError, "calendar auth"):
            calendar.call("GET", "/calendars/primary/events")

    def test_error_mapping(self):
        for status, fragment in ((401, "run `python -m skills.calendar auth`"),
                                 (403, "403"), (404, "wrong event id"), (500, "500")):
            with self.subTest(status=status):
                self.store()
                fetch, _ = api(("GET", "/calendar/v3/calendars/primary/events", http.HttpError(status, "boom", "u")))
                calendar = c.Calendar("ID", "S", c.TokenStore(self.path), fetch)
                with self.assertRaisesRegex(ToolError, re.escape(fragment)):
                    calendar.call("GET", "/calendars/primary/events")


class ToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "token.json"
        store = c.TokenStore(self.path)
        store.save({"access_token": "AT", "refresh_token": "RT", "expires_at": time.time() + 1000})

    def calendar(self, *routes):
        fetch, calls = api(*routes)
        return c.Calendar("ID", "S", c.TokenStore(self.path), fetch), calls

    def test_list_formats_times(self):
        calendar, calls = self.calendar(("GET", "/calendar/v3/calendars/primary/events", json_reply({"items": [ITEM, ALLDAY]})))
        result = execute(c.ListEvents(calendar), start="2026-12-08", end="2026-12-14")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["events"][0]["when"], "8 декабря 18:00 – 8 декабря 19:30")
        self.assertEqual(result["events"][1]["when"], "20 декабря (весь день)")
        query = calls[0][2]
        self.assertTrue(query["timeMin"].startswith("2026-12-08T00:00:00+"))
        self.assertTrue(query["timeMax"].startswith("2026-12-14T23:59:59+"))
        self.assertEqual(query["singleEvents"], "true")
        self.assertEqual(calls[0][3]["Authorization"], "Bearer AT")

    def test_search_passes_query_and_range(self):
        calendar, calls = self.calendar(("GET", "/calendar/v3/calendars/primary/events", json_reply({"items": [ITEM]})))
        result = execute(c.SearchEvents(calendar), query="встреча",
                         start="2026-12-08T00:00", end="2026-12-09T00:00")
        self.assertEqual(result["count"], 1)
        self.assertEqual(calls[0][2]["q"], "встреча")
        self.assertTrue(calls[0][2]["timeMin"].startswith("2026-12-08T00:00:00+"))

    def test_create_timed_and_allday(self):
        calendar, calls = self.calendar(("POST", "/calendar/v3/calendars/primary/events", json_reply(dict(ITEM, id="new"))))
        result = execute(c.CreateEvent(calendar), summary="  Обед  ", start="2026-12-09T13:00", remind_minutes=10)
        self.assertEqual(result["id"], "new")
        body = calls[0][4]
        self.assertEqual(body["summary"], "Обед")
        self.assertEqual(body["start"], {"dateTime": "2026-12-09T13:00+07:00"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-09T14:00+07:00"})  # час по умолчанию
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]})
        execute(c.CreateEvent(calendar), summary="Отпуск", start="2026-12-20")
        body = calls[1][4]
        self.assertEqual(body["start"], {"date": "2026-12-20"})
        self.assertEqual(body["end"], {"date": "2026-12-21"})  # у Google дата конца исключающая

    def test_update_changes_only_given_fields(self):
        calendar, calls = self.calendar(("PATCH", "/calendar/v3/calendars/primary/events/evt1", json_reply(ITEM)))
        result = execute(c.UpdateEvent(calendar), event_id="evt1", summary="Новое название")
        self.assertEqual(calls[0][4], {"summary": "Новое название"})
        self.assertEqual(result["summary"], "Встреча")
        calendar, calls = self.calendar(("PATCH", "/calendar/v3/calendars/primary/events/evt1", json_reply(ITEM)))
        execute(c.UpdateEvent(calendar), event_id="evt1", start="2026-12-10T09:00", end="2026-12-10T11:00",
                description="", location="")
        self.assertEqual(calls[0][4], {"start": {"dateTime": "2026-12-10T09:00+07:00"},
                                       "end": {"dateTime": "2026-12-10T11:00+07:00"},
                                       "description": "", "location": ""})

    def test_delete_sends_no_body(self):
        calendar, calls = self.calendar(("DELETE", "/calendar/v3/calendars/primary/events/evt1", reply("", "application/json")))
        result = execute(c.DeleteEvent(calendar), event_id="evt1")
        self.assertEqual(result, {"id": "evt1", "status": "deleted"})
        self.assertEqual(calls[0][0], "DELETE")

    def test_validation_errors(self):
        calendar, _ = self.calendar()
        cases = (
            ({"summary": "  ", "start": "2026-12-08T10:00"}, "must not be empty"),
            ({"summary": "x", "start": "завтра"}, "cannot parse"),
            ({"summary": "x", "start": "2026-12-08T10:00", "remind_minutes": -1}, "between 0 and"),
            ({"summary": "x", "start": "2026-12-08T10:00", "remind_minutes": True}, "must be of type integer"),
        )
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs):
                self.assertRegex(execute(c.CreateEvent(calendar), **kwargs), message)
        calendar, _ = self.calendar()
        self.assertRegex(execute(c.UpdateEvent(calendar), event_id="evt1"), "at least one field")


class CreateToolsTest(unittest.TestCase):
    def test_hidden_without_credentials(self):
        self.assertEqual(c.create_calendar_tools(c.Calendar("ID", "", fetch=lambda *a, **k: None)), [])

    def test_five_tools_with_credentials(self):
        settings = {"GOOGLE_CLIENT_ID": "ID", "GOOGLE_CLIENT_SECRET": "S"}
        with patch("skills.calendar.setting", side_effect=lambda name, default=None: settings.get(name, default)):
            tools = c.create_calendar_tools()
        self.assertEqual([tool.name for tool in tools], [f"calendar_{kind}" for kind in
                                                         ("list_events", "search_events", "create_event",
                                                          "update_event", "delete_event")])


if __name__ == "__main__":
    unittest.main()
