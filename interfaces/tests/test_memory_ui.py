import asyncio
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.compaction import CompactionConfig, Compactor, SUMMARY_PREFIX, SUMMARY_SYSTEM_PROMPT
from core.llm import LLMError, LLMResponse
from interfaces.agent import build_agent
from interfaces.cli.main import chat
from interfaces.service import ConversationService
from interfaces.telegram.bot import handle_message, reply_chunks
from memory import queue
from memory.short_term import load_history
from shared.db import Database


def message(text, number=1, sender=42, chat_type="private"):
    return SimpleNamespace(text=text, message_id=number, chat=SimpleNamespace(type=chat_type, id=sender),
                           from_user=SimpleNamespace(id=sender, is_bot=False), answer=AsyncMock())


class FixtureGateway:
    """Only replaces the gateway. The actual Agent builds messages and executes tools."""
    def __init__(self):
        self.fail_after_tool = False

    async def complete(self, messages, tools=None):
        last = messages[-1]
        if messages[0].get("content") == SUMMARY_SYSTEM_PROMPT:
            return LLMResponse({"role": "assistant", "content": "Обсудили первый этап."})
        if last["role"] == "tool":
            if self.fail_after_tool:
                raise LLMError("test gateway offline")
            return LLMResponse({"role": "assistant", "content": last["content"]})
        if last["content"] == "сохрани город":
            call = {"id": "call_1", "type": "function",
                    "function": {"name": "remember_fact", "arguments": '{"text":"Мой город Томск"}'}}
            return LLMResponse({"role": "assistant", "tool_calls": [call], "content": None})
        users = [m["content"] for m in messages if m["role"] == "user"]
        return LLMResponse({"role": "assistant", "content": " | ".join(users)})


class Conversations(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Database(self.root / "state.sqlite3")
        self.gateway = FixtureGateway()

    def service(self, owner="42"):
        factory = partial(build_agent, llm=self.gateway, workspace_root=self.root / "work")
        return ConversationService(Database(self.db.path), owner, factory)

    async def test_real_adapters_continue_both_ways_after_restart(self):
        first = message("Из Telegram")
        await handle_message(first, self.service())
        first.answer.assert_awaited_once_with("Из Telegram")
        output = io.StringIO()
        with patch("builtins.input", side_effect=["Из CLI", "/exit"]), redirect_stdout(output):
            await chat(self.service())
        self.assertIn("Из Telegram | Из CLI", output.getvalue())
        third = message("Снова тут", 2)
        await handle_message(third, self.service())
        third.answer.assert_awaited_once_with("Из Telegram | Из CLI | Снова тут")

    async def test_duplicate_update_reuses_committed_reply(self):
        for _ in range(2):
            await handle_message(message("/new"), self.service())
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ui_jobs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 1)

    async def test_facts_survive_new_session_and_tool_protocol_is_saved(self):
        svc = self.service()
        await svc.submit("telegram", "сохрани город")
        with self.db.transaction() as conn:
            history = load_history(conn, "42", 1)
        self.assertEqual([m["role"] for m in history], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(history[1]["tool_calls"][0]["id"], history[2]["tool_call_id"])
        await svc.submit("cli", "/new")
        self.assertEqual(await svc.submit("cli", "/history"), "Диалог пока пуст.")
        self.assertIn("Томск", await self.service().submit("cli", "/recall городе"))
        await svc.submit("cli", "/use 1")
        self.assertIn("сохрани город", await svc.submit("cli", "/history"))

    async def test_failed_turn_rolls_back_history_and_staged_fact(self):
        self.gateway.fail_after_tool = True
        svc = self.service()
        self.assertIn("offline", await svc.submit("telegram", "сохрани город"))
        self.assertEqual(await svc.submit("cli", "/recall Томск"), "Совпадений нет.")
        self.assertEqual(await svc.submit("cli", "/history"), "Диалог пока пуст.")

    async def test_compaction_snapshot_survives_reopen(self):
        svc = self.service()
        original_factory = svc.agent_factory

        def compacting_agent(*args):
            agent = original_factory(*args)
            agent.compactor = Compactor(self.gateway, CompactionConfig(context_tokens=750))
            return agent

        svc.agent_factory = compacting_agent
        await svc.submit("telegram", "Первый этап. " * 400)
        await svc.submit("cli", "Что дальше?")
        with Database(self.db.path).transaction() as conn:
            history = load_history(conn, "42", 1)
        self.assertTrue(history[0]["content"].startswith(SUMMARY_PREFIX))
        self.assertEqual(history[-2]["content"], "Что дальше?")

    async def test_ranked_facts_in_another_session(self):
        svc = self.service()
        await svc.submit("cli", "/remember Любимая музыка — рок")
        await svc.submit("cli", "/remember Любимая книга — Дюна")
        await svc.submit("cli", "/new")
        answer = await self.service().submit("telegram", "/recall книгу")
        self.assertEqual(answer, "Любимая книга — Дюна")

    async def test_private_owners_are_isolated(self):
        svc = self.service()
        for event in [message("ignore", sender=2), message("ignore", chat_type="group")]:
            await handle_message(event, svc)
            event.answer.assert_not_awaited()
        await svc.submit("cli", "/remember Люблю кофе")
        other = self.service("2")
        self.assertEqual(await other.submit("cli", "/recall кофе"), "Совпадений нет.")
        self.assertIn("нет", await other.submit("cli", "/use 1"))

    async def test_fifo_between_independent_connections(self):
        one, two = self.service(), self.service()
        original = self.gateway.complete
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(messages, tools=None):
            if messages[-1]["content"] == "A":
                entered.set()
                await release.wait()
            return await original(messages, tools)

        self.gateway.complete = delayed
        first = asyncio.create_task(one.submit("telegram", "A"))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(two.submit("cli", "B"))
        await asyncio.sleep(0)
        self.assertFalse(second.done())
        release.set()
        self.assertEqual(await asyncio.wait_for(asyncio.gather(first, second), 3), ["A", "A | B"])

    async def test_recover_queue_after_worker_exits(self):
        job = queue.enqueue(self.db, "42", "cli", "one", "should not replay")
        queued = queue.enqueue(self.db, "42", "telegram", "two", "queued")
        # A separate OS process claims the first task and exits with the lock held.
        script = (
            "from memory import queue; from shared.db import Database; import os, sys; "
            "db=Database(sys.argv[1]); lock=queue.worker_lock(db,'42'); assert lock.__enter__(); "
            "assert queue.claim(db,'42'); os._exit(0)"
        )
        subprocess.run([sys.executable, "-c", script, str(self.db.path)],
                       cwd=Path(__file__).resolve().parents[2], check=True, timeout=10)
        await self.service().resume()
        self.assertIn("прервалась", queue.result(self.db, "42", job))
        self.assertEqual(queue.result(self.db, "42", queued), "queued")

    def test_long_telegram_reply_roundtrips_with_emoji(self):
        text = "А😀" * 5000
        chunks = list(reply_chunks(text))
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) <= 8192 for chunk in chunks))
