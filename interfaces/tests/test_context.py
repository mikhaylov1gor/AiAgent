"""Команды контекстного окна и настройка compaction."""
import os
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from core.compaction import SUMMARY_PREFIX, SUMMARY_SYSTEM_PROMPT, CompactionConfig, Compactor
from core.llm import LLMError, LLMResponse
from interfaces.agent import build_agent, compaction_config
from interfaces.cli.status import Status
from interfaces.service import HELP, ConversationService
from memory.short_term import load_history
from shared.db import Database


class Model:
    def __init__(self):
        self.summaries = 0
        self.broken = False

    async def complete(self, messages, tools=None):
        if messages[0]["content"] == SUMMARY_SYSTEM_PROMPT:
            if self.broken:
                raise LLMError("summary model offline")
            self.summaries += 1
            return LLMResponse({"role": "assistant", "content": "краткая сводка"})
        return LLMResponse({"role": "assistant", "content": "ответ " * 300})


class ContextCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / "data" / "state.sqlite3"
        self.model = Model()
        environment = patch.dict(os.environ, {"LLM_CONTEXT_TOKENS": "100000"})
        environment.start()
        self.addCleanup(environment.stop)

    def service(self, **options):
        factory = partial(build_agent, llm=self.model, workspace_root=self.root / "work")
        return ConversationService(Database(self.db_path), "42", factory, **options)

    def history(self):
        with Database(self.db_path).transaction() as conn:
            return load_history(conn, "42", 1)

    async def talk(self, service, turns=3):
        for number in range(turns):
            await service.submit("cli", f"вопрос {number} " + "подробности " * 100)

    async def test_context_report_grows_with_the_dialog_without_calling_the_model(self):
        service = self.service()
        empty = await service.submit("cli", "/context")
        self.assertIn("сообщений в контексте: 0", empty)
        self.assertIn("из 100 000 токенов", empty)
        self.assertIn("Сводка более ранних реплик: нет", empty)
        await self.talk(service)
        before = self.history()
        full = await service.submit("telegram", "/context")
        self.assertIn("сообщений в контексте: 6", full)
        self.assertNotIn("диалог: ~0\n", full)
        self.assertEqual(self.history(), before)
        self.assertEqual(self.model.summaries, 0)

    async def test_compact_replaces_old_turns_and_survives_restart(self):
        service = self.service()
        await self.talk(service)
        reply = await service.submit("cli", "/compact")
        self.assertIn("сжат", reply)
        history = self.history()
        self.assertTrue(history[0]["content"].startswith(SUMMARY_PREFIX))
        self.assertLess(len(history), 6)
        self.assertIn("Сводка более ранних реплик: есть",
                      await self.service().submit("cli", "/context"))

    async def test_nothing_to_compact_and_failed_summary_keep_history(self):
        service = self.service()
        self.assertIn("Сжимать нечего", await service.submit("cli", "/compact"))
        await self.talk(service)
        before = self.history()
        self.model.broken = True
        self.assertIn("offline", await service.submit("cli", "/compact"))
        self.assertEqual(self.history(), before)

    async def test_configured_window_triggers_auto_compaction(self):
        screen = []
        status = Status(enabled=True, write=screen.append, columns=lambda: 200)
        with patch.dict(os.environ, {"LLM_CONTEXT_TOKENS": "9000"}):
            service = self.service(progress=status)
            async with status.working():
                await self.talk(service, turns=12)
        self.assertGreater(self.model.summaries, 0)
        self.assertIn("⟳ контекст сжат", "".join(screen))
        self.assertTrue(self.history()[0]["content"].startswith(SUMMARY_PREFIX))

    async def test_too_small_window_is_pointed_out(self):
        with patch.dict(os.environ, {"LLM_CONTEXT_TOKENS": "500"}):
            self.assertIn("окно мало", await self.service().submit("cli", "/context"))

    def test_window_setting(self):
        self.assertEqual(compaction_config().context_tokens, 100000)
        for bad in ("abc", "-1", "0"):
            with patch.dict(os.environ, {"LLM_CONTEXT_TOKENS": bad}):
                with self.assertRaisesRegex(ValueError, "LLM_CONTEXT_TOKENS"):
                    compaction_config()
        dotenv = self.root / ".env"
        dotenv.write_text("LLM_CONTEXT_TOKENS=32000\n")
        with patch.dict(os.environ, {"LLM_CONTEXT_TOKENS": ""}), patch("shared.config.DOTENV", dotenv):
            self.assertEqual(compaction_config().context_tokens, 32000)
        self.assertIn("/compact", HELP)

    def test_summary_uses_a_separate_gateway_client(self):
        agent = build_agent(Database(self.db_path), "42", [], workspace_root=self.root / "work")
        agent.llm.on_delta = print
        self.assertIsNot(agent.compactor.llm, agent.llm)
        self.assertIsNone(agent.compactor.llm.on_delta)
        self.assertEqual(agent.compactor.llm.config, agent.llm.config)


if __name__ == "__main__":
    unittest.main()
