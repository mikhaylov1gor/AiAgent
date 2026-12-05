"""Индикатор работы агента."""
import asyncio
import io
import json
import unittest
from contextlib import redirect_stdout
from functools import partial
from unittest.mock import patch

from interfaces.cli.approval import TerminalApproval
from interfaces.cli.main import chat
from interfaces.cli.status import Status, describe
from interfaces.tests import test_permissions
from memory import queue
from shared.db import Database

CLEAR = "\r\x1b[2K"


class Describe(unittest.TestCase):
    def test_tool_descriptions(self):
        self.assertEqual(describe("write_file", '{"path":"a.txt"}'), "Записываю файл: a.txt")
        self.assertEqual(describe("shell", json.dumps({"command": "ls\nrm x"})),
                         "Выполняю команду: ls")
        for arguments in ("not json", "[]", "{}", '{"path":5}'):
            self.assertEqual(describe("read_file", arguments), "Читаю файл")
        self.assertEqual(describe("other", "{}"), "Выполняю other")


class Indicator(unittest.IsolatedAsyncioTestCase):
    setUp = test_permissions.CliPermissions.setUp
    plan_game = test_permissions.CliPermissions.plan_game

    def build(self, columns=200):
        self.screen = io.StringIO()
        self.status = Status(enabled=True, write=self.screen.write, columns=lambda: columns,
                             delay=0, interval=0.01)
        factory = partial(
            test_permissions.build_agent, llm=self.model, workspace_root=self.root / "work",
            shell_executor=self.executor)
        approval = TerminalApproval(interactive=lambda: True, flush=lambda: None,
                                    before_output=self.status.clear)
        return test_permissions.ConversationService(
            Database(self.db_path), "42", factory, approval_ui=approval, progress=self.status)

    def slow_model(self):
        original = self.model.complete

        async def complete(messages, tools=None):
            await asyncio.sleep(0.05)
            return await original(messages, tools)

        self.model.complete = complete

    async def test_shows_thinking_and_tools_and_is_cleared_before_output(self):
        service = self.build()
        self.slow_model()
        text = self.plan_game()
        lines = iter([text, "/exit"])
        with redirect_stdout(self.screen), patch("builtins.input", return_value="1"):
            await chat(service, lambda: next(lines), self.status)
        output = self.screen.getvalue()
        self.assertIn("Думаю · 0 с", output)
        # перед вопросом, отчётом и ответом строка состояния стёрта
        for marker in ("\n  Разрешить создание", "  ✓ Записан файл", "Готово."):
            rest = output[:output.index(marker)].rsplit(CLEAR, 1)[-1]
            self.assertFalse(rest[:1] in tuple("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"), (marker, rest))
        self.assertTrue(output.rstrip().endswith("Готово."))

    async def test_tool_name_is_visible_while_it_runs(self):
        class Slow:
            async def execute(inner, request):
                await asyncio.sleep(0.05)
                return {}

        self.executor = Slow()
        service = self.build()
        self.model.plans["запусти"] = [("shell", {"command": "sleep 1\x1b[2J"})]
        async with self.status.working():
            await service.submit("cli", "запусти")
        self.assertIn("Выполняю команду: sleep 1\\x1b[2J", self.screen.getvalue())
        self.assertNotIn("\x1b[2J", self.screen.getvalue().replace(CLEAR, ""))

    async def test_waiting_for_another_worker_and_foreign_task(self):
        service = self.build()
        self.slow_model()
        db = Database(self.db_path)
        async with self.status.working():
            with queue.worker_lock(db, "42") as acquired:
                self.assertTrue(acquired)
                task = asyncio.create_task(service.submit("cli", "привет"))
                await asyncio.sleep(0.15)
            await task
            queue.enqueue(db, "42", "telegram", "t", "из бота")
            await service.submit("cli", "ещё")
        self.assertIn("Жду своей очереди", self.screen.getvalue())
        self.assertIn("Задача из Telegram. Думаю", self.screen.getvalue())

    async def test_reasoning_and_steps_stay_on_screen(self):
        service = self.build(columns=40)

        class Thinking:
            on_delta = None

            async def complete(inner, messages, tools=None):
                if inner.on_delta and messages[-1]["role"] == "user":
                    for part in ("Сначала посмотрю, что лежит ", "в рабочей папке пользователя.\n",
                                 "Потом отвечу\x1b[2J"):
                        inner.on_delta("reasoning", part)
                    inner.on_delta("content", "Готово")
                return await self.model.complete(messages, tools)

        original = service.agent_factory
        service.agent_factory = partial(original.func, llm=Thinking(), **{
            k: v for k, v in original.keywords.items() if k != "llm"})
        self.model.plans["что там"] = [("list_dir", {})]
        async with self.status.working():
            await service.submit("cli", "что там")
            history = test_permissions.json.dumps(self.model.results)
        output = self.screen.getvalue()
        thoughts = [line for line in output.split("\n") if "│" in line]
        self.assertGreaterEqual(len(thoughts), 3)
        self.assertIn("пользователя", " ".join(thoughts))
        self.assertIn("• Смотрю папку", output)
        self.assertIn("Потом отвечу\\x1b[2J", output)
        self.assertNotIn("\x1b[2J", output.replace(CLEAR, ""))
        self.assertNotIn("Сначала", history)

    async def test_line_never_wraps_and_instant_work_shows_nothing(self):
        screen = io.StringIO()
        status = Status(enabled=True, write=screen.write, columns=lambda: 20, delay=0,
                        interval=0.01)
        async with status.working():
            status._set("Записываю файл: " + "x" * 100)
            await asyncio.sleep(0.03)
        for frame in screen.getvalue().split(CLEAR):
            self.assertLess(len(frame), 20, repr(frame))
        quiet = io.StringIO()
        async with Status(enabled=True, write=quiet.write).working():
            pass
        disabled = io.StringIO()
        async with Status(write=disabled.write, delay=0).working():
            await asyncio.sleep(0.02)
        self.assertEqual((quiet.getvalue(), disabled.getvalue()), ("", ""))


if __name__ == "__main__":
    unittest.main()
