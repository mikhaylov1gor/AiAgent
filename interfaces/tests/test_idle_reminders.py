import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from interfaces.cli.main import chat
from shared.db import Database
from skills.reminders import CreateReminder, ReminderScheduler


class IdleReminders(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_while_prompt_waits(self):
        for custom_reader in (True, False):
            with self.subTest(custom_reader=custom_reader), tempfile.TemporaryDirectory() as tmp:
                db = Database(Path(tmp) / "state.db")
                start = datetime(2026, 12, 5, tzinfo=timezone.utc)
                waiting = threading.Event()
                delivered = threading.Event()

                async def sink(message):
                    if waiting.is_set() and "пинг" in message:
                        delivered.set()

                def clock():
                    return start + timedelta(minutes=int(waiting.is_set()))

                def read(*args):
                    waiting.set()
                    self.assertTrue(delivered.wait(3), "Напоминание ждало ввода")
                    return "/exit"

                scheduler = ReminderScheduler(db, "local", sink=sink, clock=clock, interval=.01)
                CreateReminder(db, "local", clock=lambda: start).execute("пинг", in_minutes=1)
                service = Mock(db=db, owner="local", resume=AsyncMock())
                with patch("interfaces.cli.main.start_reminders", side_effect=lambda *_: scheduler.start()):
                    with patch("builtins.input", read):
                        await chat(service, read if custom_reader else None)