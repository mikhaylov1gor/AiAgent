"""Сценарии разрешений через настоящий CLI, сервис, очередь и agent loop."""
import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.llm import LLMResponse
from interfaces import presence
from interfaces.agent import build_agent
from interfaces.cli.approval import TerminalApproval
from interfaces.cli.main import chat
from interfaces.service import ConversationService
from memory import queue
from shared.db import Database


class PlannedModel:
    """Тестовая модель: на каждую реплику выполняет заранее заданные tool calls."""

    def __init__(self):
        self.plans = {}
        self.results = []
        self.tool_names = set()

    async def complete(self, messages, tools=None):
        self.tool_names.update(t["function"]["name"] for t in tools or [])
        start = max(i for i, m in enumerate(messages) if m["role"] == "user")
        done = [m for m in messages[start:] if m["role"] == "tool"]
        plan = self.plans.get(messages[start]["content"], [])
        if done:
            self.results.append(done[-1]["content"])
        if len(done) >= len(plan):
            return LLMResponse({"role": "assistant", "content": "Готово."})
        name, args = plan[len(done)]
        call = {"id": f"call_{len(messages)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}
        return LLMResponse({"role": "assistant", "content": None, "tool_calls": [call]})


class Executor:
    def __init__(self):
        self.runs = []

    def execute(self, request):
        self.runs.append(request)
        return {"stdout": "", "exit_code": 0}


class CliPermissions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root / "Новая папка"
        self.db_path = self.root / "data" / "state.sqlite3"
        self.model = PlannedModel()
        self.executor = Executor()
        self.interactive = True

    def service(self, cli=True, owner="42"):
        factory = partial(build_agent, llm=self.model, workspace_root=self.root / "work",
                          shell_executor=self.executor)
        ui = TerminalApproval(interactive=lambda: self.interactive, flush=lambda: None)
        return ConversationService(Database(self.db_path), owner, factory,
                                   approval_ui=ui if cli else None)

    def plan_game(self, text="Создай крестики-нолики"):
        text = f"{text} в {self.out}"
        self.model.plans[text] = [
            ("write_file", {"path": str(self.out / "index.html"), "content": "<html>"}),
            ("write_file", {"path": str(self.out / "game.js"), "content": "//"}),
        ]
        return text

    async def run_cli(self, *keys, service=None):
        """Строки ввода идут и в «Вы:», и в приглашения разрешений."""
        answers = iter(keys)
        self.asked = []

        def fake_input(prompt=""):
            self.asked.append(prompt)
            value = next(answers, EOFError())
            if isinstance(value, BaseException):
                raise value
            return value

        output = io.StringIO()
        with patch("builtins.input", fake_input), redirect_stdout(output):
            await chat(service or self.service())
        return output.getvalue()

    def prompts(self):
        return sum("Ваш выбор" in p for p in self.asked)

    async def test_two_files_one_prompt_and_real_paths(self):
        output = await self.run_cli(self.plan_game(), "1", "/exit")
        self.assertEqual(self.prompts(), 1)
        self.assertEqual(output.count("Разрешить создание и изменение файлов"), 1)
        self.assertIn(f"\n    {self.out}\n", output)
        self.assertIn("Первое действие: создать index.html", output)
        for name in ("index.html", "game.js"):
            self.assertTrue((self.out / name).is_file())
            self.assertIn(f"✓ Записан файл: {self.out / name}", output)

    async def test_new_task_asks_again_even_after_restart(self):
        first, second = self.plan_game(), self.plan_game("Переделай игру")
        await self.run_cli(first, "1", "/exit")
        await self.run_cli(second, "2", "/exit")
        self.assertEqual(self.prompts(), 1)
        self.assertEqual(json.loads(self.model.results[-1])["reason"], "already_declined")

    async def test_two_tasks_in_one_process(self):
        output = await self.run_cli(self.plan_game(), "1", self.plan_game("Ещё раз"), "1")
        self.assertEqual(output.count("[1] Разрешить для этой задачи"), 2)

    async def test_refusal_eof_and_pipe_change_nothing(self):
        text = self.plan_game()
        for keys, interactive in (((text, "да", "2"), True), ((text, EOFError()), True),
                                  ((text,), False)):
            self.interactive = interactive
            await self.run_cli(*keys)
            self.assertFalse(self.out.exists())
        self.assertEqual(self.prompts(), 0)  # без терминала ответ даже не читается

    async def test_ctrl_c_cancels_the_task_and_cli_continues(self):
        output = await self.run_cli(self.plan_game(), KeyboardInterrupt(), "/session", "/exit")
        self.assertIn("Задача отменена", output)
        self.assertIn("Текущая сессия", output)
        self.assertFalse(self.out.exists())

    async def test_cli_worker_does_not_approve_a_telegram_task(self):
        telegram_text = self.plan_game("Из Telegram")
        job = queue.enqueue(Database(self.db_path), "42", "telegram", "t1", telegram_text)
        self.model.plans["привет"] = []
        output = await self.run_cli("привет", "1", "/exit")
        self.assertNotIn("Разрешить", output)
        self.assertEqual(self.prompts(), 0)
        self.assertFalse(self.out.exists())
        reply = queue.result(Database(self.db_path), "42", job)
        self.assertIn("не поддерживается", reply)
        self.assertIn(str(self.out), reply)

    async def test_cli_grant_is_not_visible_to_telegram_or_another_owner(self):
        await self.run_cli(self.plan_game(), "1", "/exit")
        (self.out / "index.html").write_text("kept")
        telegram = await self.service().submit("telegram", self.plan_game("Из Telegram"))
        self.assertIn("не поддерживается", telegram)
        other = await self.run_cli(self.plan_game("Другой"), "2",
                                   service=self.service(owner="7"))
        self.assertIn("Разрешить создание", other)
        self.assertEqual((self.out / "index.html").read_text(), "kept")

    async def test_worker_without_prompts_leaves_a_live_cli_task_to_its_process(self):
        cli, telegram = self.service(), self.service(cli=False)
        text = self.plan_game()
        db = Database(self.db_path)
        job_id = presence.request_id(cli.instance, "one")
        with presence.hold(db, cli.instance):
            queue.enqueue(db, "42", "cli", job_id, text)
            await telegram.resume()
            with db.transaction() as conn:
                self.assertEqual(conn.execute("SELECT status FROM ui_jobs").fetchone()[0],
                                 "pending")
        await telegram.resume()  # CLI завершился: задача выполняется без подтверждений
        self.assertFalse(self.out.exists())
        self.assertIn("не поддерживается", queue.result(db, "42", 1))

    async def test_cli_prompt_even_if_telegram_waits_at_the_same_time(self):
        cli, telegram = self.service(), self.service(cli=False)
        self.model.plans["привет"] = []
        with patch("builtins.input", return_value="1"), redirect_stdout(io.StringIO()):
            await asyncio.wait_for(asyncio.gather(
                cli.submit("cli", self.plan_game()), telegram.submit("telegram", "привет")), 5)
        self.assertTrue((self.out / "game.js").is_file())
        self.assertEqual(list(self.db_path.parent.glob("*.presence-*")), [])

    async def test_shell_prompt_approval_and_refusal(self):
        self.out.mkdir()
        run = ("shell", {"command": "echo hi > a\necho \x1b[2J", "folder": str(self.out),
                         "changes_files": True})
        self.model.plans["запусти"] = [run, run, run]
        output = await self.run_cli("запусти", "1", "2", "/exit")
        self.assertEqual(self.prompts(), 2)  # одобрение одноразовое, отказ запоминается
        self.assertEqual(len(self.executor.runs), 1)
        self.assertEqual((self.executor.runs[0].host_dir, self.executor.runs[0].mode),
                         (self.out, "rw"))
        for part in ("Оболочка: bash", "| echo hi > a", "| echo \\x1b[2J",
                     f"Рабочий каталог: {self.out}", "(rw)", "[1] Разрешить один запуск"):
            self.assertIn(part, output)
        self.assertNotIn("\x1b", output)

    async def test_default_assembly_calls_the_infra_adapter_only_after_approval(self):
        self.out.mkdir()
        factory = partial(build_agent, llm=self.model, workspace_root=self.root / "work")
        service = ConversationService(
            Database(self.db_path), "42", factory,
            approval_ui=TerminalApproval(interactive=lambda: True, flush=lambda: None))
        command = "echo  'как есть'"
        self.model.plans["запусти"] = [("shell", {"command": command, "folder": str(self.out)})]
        run = AsyncMock(return_value={"stdout": "", "exit_code": 0})
        with patch("infra.sandbox.executor.run_approved", run), redirect_stdout(io.StringIO()):
            with patch("builtins.input", return_value="2"):
                await service.submit("cli", "запусти")
            run.assert_not_awaited()
            with patch("builtins.input", return_value="1"):
                await service.submit("cli", "запусти")
        run.assert_awaited_once_with(self.out, "ro", "bash", command, 30)
        self.assertIn("shell", self.model.tool_names)


if __name__ == "__main__":
    unittest.main()
