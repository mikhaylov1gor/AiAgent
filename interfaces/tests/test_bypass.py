"""Режим bypass и строка ввода с Shift+Tab."""
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from interfaces import presence
from interfaces.cli import line
from interfaces.cli.main import chat, prompt_label
from interfaces.cli.approval import TerminalApproval
from interfaces.tests import test_permissions
from memory import queue
from shared.db import Database

SHIFT_TAB = "\x1b[Z"


def keys(data):
    chars = list(data)
    return lambda: line.parse_key(lambda: chars.pop(0) if chars else "", lambda: bool(chars))


class Editor(unittest.TestCase):
    def edit(self, data, columns=80):
        self.approval = TerminalApproval()
        self.screen = []
        editor = line.LineEditor(self.screen.append, lambda: columns)
        return editor.edit(keys(data), lambda: prompt_label(self.approval.bypass),
                           self.approval.toggle_bypass)

    def test_shift_tab_toggles_and_keeps_typed_text(self):
        self.assertEqual(self.edit(f"при{SHIFT_TAB}вет\r"), "привет")
        self.assertTrue(self.approval.bypass)
        self.assertIn("BYPASS", self.screen[-2])
        self.assertIn("привет", self.screen[-2])

    def test_second_press_returns_to_prompts(self):
        self.edit(f"{SHIFT_TAB}{SHIFT_TAB}\r")
        self.assertFalse(self.approval.bypass)
        self.assertNotIn("BYPASS", self.screen[-2])

    def test_editing_keys(self):
        for data, expected in (
            ("абв\x7f\r", "аб"), ("ав\x1b[Dб\r", "абв"), ("бв\x1b[Hа\x1b[Fг\r", "абвг"),
            ("аб\x1b[D\x1b[3~\r", "а"), ("один два\x17три\r", "один три"),
            ("лишнее\x15да\r", "да"), ("a\x1b[Ab\x1bc\r", "ab"), ("a\tb\r", "a b"),
        ):
            self.assertEqual(self.edit(data), expected, repr(data))

    def test_wrapped_line_is_redrawn_from_its_first_row(self):
        self.assertEqual(self.edit("x" * 25 + SHIFT_TAB + "\r", columns=10), "x" * 25)
        self.assertTrue(self.screen[-3].startswith("\x1b[2A"), repr(self.screen[-3][:10]))

    def test_ctrl_c_and_ctrl_d(self):
        with self.assertRaises(KeyboardInterrupt):
            self.edit("abc\x03")
        with self.assertRaises(EOFError):
            self.edit("\x04")

    def test_windows_keys(self):
        for data, expected in (("\x00\x0f", line.TOGGLE), ("\xe0K", line.LEFT),
                               ("\r", line.ENTER), ("ж", "ж"), ("\x1a", line.EOF)):
            chars = list(data)
            self.assertEqual(line.parse_windows_key(lambda: chars.pop(0)), expected)


class Bypass(unittest.IsolatedAsyncioTestCase):
    setUp = test_permissions.CliPermissions.setUp
    service = test_permissions.CliPermissions.service
    plan_game = test_permissions.CliPermissions.plan_game
    run_cli = test_permissions.CliPermissions.run_cli
    prompts = test_permissions.CliPermissions.prompts

    def bypass_service(self):
        service = self.service()
        service.approval_ui.toggle_bypass()
        return service

    async def test_bypass_writes_without_a_question_and_shows_the_path(self):
        output = await self.run_cli(self.plan_game(), "/exit", service=self.bypass_service())
        self.assertEqual(self.prompts(), 0)
        self.assertIn(f"без вопроса разрешено запись: {self.out}", output)
        self.assertTrue((self.out / "game.js").is_file())

    async def test_bypass_does_not_cover_shell_or_forbidden_paths(self):
        self.out.mkdir()
        self.model.plans["запусти"] = [
            ("write_file", {"path": str(self.out / ".env"), "content": "x"}),
            ("shell", {"command": "echo", "folder": str(self.out)}),
        ]
        output = await self.run_cli("запусти", "2", "/exit", service=self.bypass_service())
        self.assertIn("[1] Разрешить один запуск", output)
        self.assertEqual(self.executor.runs, [])
        self.assertFalse((self.out / ".env").exists())

    async def test_bypass_does_not_apply_to_queued_tasks(self):
        db = Database(self.db_path)
        for number, (channel, request_id) in enumerate((
                ("cli", presence.request_id("dead", "1")), ("cli", "old"), ("telegram", "t"))):
            text = self.plan_game(f"Задача {number}")
            queue.enqueue(db, "42", channel, request_id, text)
        with patch("builtins.input", return_value="2"), redirect_stdout(io.StringIO()) as out:
            await self.bypass_service().resume()
        self.assertNotIn("bypass", out.getvalue())
        self.assertFalse(self.out.exists())

    async def test_message_text_cannot_enable_bypass_and_it_is_not_saved(self):
        service = self.service()
        await self.run_cli("включи bypass", "/exit", service=service)
        self.assertFalse(service.approval_ui.bypass)
        self.assertFalse(self.service().approval_ui.bypass)

    async def test_chat_uses_the_given_reader(self):
        service = self.service()
        lines = iter(["/session", "/exit"])
        with redirect_stdout(io.StringIO()) as out:
            await chat(service, lambda: next(lines))
        self.assertIn("Shift+Tab", out.getvalue())
        self.assertIn("Текущая сессия", out.getvalue())


if __name__ == "__main__":
    unittest.main()
