"""Both channels enqueue here. Only the owner lock holder invokes Agent.run()."""
import asyncio
import logging
from uuid import uuid4

from core.llm import LLMError
from interfaces.agent import build_agent
from memory import queue
from memory.long_term import recall, remember
from memory.session import active_session, list_sessions, new_session, select_session
from memory.short_term import load_history, save_history

log = logging.getLogger(__name__)
HELP = (
    "/session — текущий диалог\n/sessions — список диалогов\n/new — начать диалог\n"
    "/use ID — вернуться к диалогу\n/history — последние 20 реплик\n"
    "/remember текст — сохранить факт\n/recall запрос — найти факты"
)


def command_reply(conn, owner, text):
    pieces = text.split(maxsplit=1)
    command = pieces[0].lower()
    argument = pieces[1] if len(pieces) > 1 else ""
    if command in ("/start", "/help"):
        return HELP
    if command == "/new":
        return f"Начат диалог #{new_session(conn, owner)}"
    session_id = active_session(conn, owner)
    if command == "/session":
        return f"Текущая сессия #{session_id}"
    if command == "/sessions":
        return "\n".join(f"#{sid}" + (" (текущая)" if sid == session_id else "")
                         for sid in list_sessions(conn, owner))
    if command == "/use":
        if not argument.isascii() or not argument.isdigit() or len(argument) > 18:
            raise ValueError("Укажите номер сессии, например /use 1.")
        select_session(conn, owner, int(argument))
        return f"Текущая сессия #{argument}"
    if command == "/remember":
        remember(conn, owner, argument)
        return "Факт сохранён."
    if command == "/recall":
        if not argument:
            raise ValueError("Введите /recall и слова для поиска.")
        return "\n".join(recall(conn, owner, argument)) or "Совпадений нет."
    if command == "/history":
        labels = {"user": "Вы", "assistant": "Ассистент"}
        lines = [f"{labels[m['role']]}: {m['content']}" for m in load_history(conn, owner, session_id)
                 if m["role"] in labels and m.get("content")]
        return "\n".join(lines[-20:]) or "Диалог пока пуст."
    return "Неизвестная команда. Список команд: /help."


class ConversationService:
    def __init__(self, db, owner, agent_factory=build_agent):
        self.db = db
        self.owner = owner
        self.agent_factory = agent_factory

    async def submit(self, channel, text, request_id=None):
        text = text.strip()
        if not text:
            return "Введите сообщение."
        job_id = queue.enqueue(self.db, self.owner, channel, request_id or uuid4().hex, text)
        while True:
            reply = queue.result(self.db, self.owner, job_id)
            if reply is not None:
                return reply
            with queue.worker_lock(self.db, self.owner) as acquired:
                if acquired:
                    await self._process_next()
                    continue
            await asyncio.sleep(0.1)

    async def resume(self):
        """Finish waiting work after startup, including items queued by another channel."""
        with queue.worker_lock(self.db, self.owner) as acquired:
            if acquired:
                while await self._process_next():
                    pass

    async def _process_next(self):
        job = queue.claim(self.db, self.owner)
        if job is None:
            return False
        try:
            await self._run(job)
        except (LLMError, ValueError) as exc:
            with self.db.transaction() as conn:
                queue.finish(conn, job["id"], str(exc), "failed")
        except Exception:
            log.exception("Failed to process conversation job %s", job["id"])
            with self.db.transaction() as conn:
                queue.finish(conn, job["id"], "Не удалось обработать сообщение.", "failed")
        return True

    async def _run(self, job):
        text = job["input"]
        with self.db.transaction() as conn:
            if text.startswith("/"):
                reply = command_reply(conn, self.owner, text)
                queue.finish(conn, job["id"], reply)
                return
            session_id = active_session(conn, self.owner)
            history = load_history(conn, self.owner, session_id)

        pending = []
        agent = self.agent_factory(self.db, self.owner, pending)
        agent.history[:] = history
        reply = await agent.run(text)
        with self.db.transaction() as conn:
            save_history(conn, self.owner, session_id, agent.history)
            for fact in pending:
                remember(conn, self.owner, fact)
            queue.finish(conn, job["id"], reply)
