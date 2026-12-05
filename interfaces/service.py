"""Both channels enqueue here. Only the owner lock holder invokes Agent.run()."""
import asyncio
import logging
from contextlib import nullcontext
from uuid import uuid4

from core.llm import LLMError
from core.permissions import TaskCancelled, TaskPermissions
from interfaces import presence
from interfaces.agent import build_agent
from memory import queue
from memory.long_term import recall, remember
from memory.session import active_session, list_sessions, new_session, select_session
from memory.short_term import load_history, save_history

log = logging.getLogger(__name__)
HELP = (
    "/session — текущий диалог\n/sessions — список диалогов\n/new — начать диалог\n"
    "/use ID — вернуться к диалогу\n/history — последние 20 реплик\n"
    "/remember текст — сохранить факт\n/recall запрос — найти факты\n"
    "/context — заполнение контекстного окна\n/compact — сжать историю в сводку"
)
CONTEXT_COMMANDS = ("/context", "/compact")


def _number(value):
    return f"{value:,}".replace(",", " ")


def context_report(session_id, usage):
    percent = 100 * usage.total / usage.limit
    filled = min(20, round(percent / 5))
    lines = [
        f"Сессия #{session_id}, сообщений в контексте: {usage.messages}",
        f"[{'█' * filled}{'░' * (20 - filled)}] ~{_number(usage.total)} из "
        f"{_number(usage.limit)} токенов ({percent:.0f}%)",
        f"  системный промпт и инструменты: ~{_number(usage.base)}",
        f"  диалог: ~{_number(max(usage.total - usage.base, 0))}",
        f"Автосжатие после ~{_number(usage.trigger)}, "
        f"до него ~{_number(max(usage.trigger - usage.total, 0))}",
        f"Сводка более ранних реплик: {'есть' if usage.summarized else 'нет'}",
        "Числа — оценка по длине текста.",
    ]
    if usage.base >= usage.trigger:
        lines.append("Внимание: окно мало даже для промпта и инструментов. "
                     "Проверьте LLM_CONTEXT_TOKENS.")
    return "\n".join(lines)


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
    def __init__(self, db, owner, agent_factory=build_agent, approval_ui=None,
                 approval_channel="cli", progress=None):
        self.db = db
        self.owner = owner
        self.agent_factory = agent_factory
        # Подтверждения показываются только задачам из approval_channel
        self.approval_ui = approval_ui
        self.approval_channel = approval_channel
        self.instance = uuid4().hex
        self.progress = progress  # необязательный индикатор работы: attach() и waiting()

    async def submit(self, channel, text, request_id=None):
        text = text.strip()
        if not text:
            return "Введите сообщение."
        interactive = (self.approval_ui is not None and channel == self.approval_channel
                       and request_id is None)
        if interactive:  # пока процесс ждёт ответа, его задачу не заберёт другой
            request_id = presence.request_id(self.instance, uuid4().hex)
        with presence.hold(self.db, self.instance) if interactive else nullcontext():
            job_id = queue.enqueue(self.db, self.owner, channel, request_id or uuid4().hex, text)
            try:
                return await self._wait(job_id)
            except BaseException:
                if interactive:
                    self._cancel_pending(job_id)
                raise

    async def _wait(self, job_id):
        while True:
            reply = queue.result(self.db, self.owner, job_id)
            if reply is not None:
                return reply
            with queue.worker_lock(self.db, self.owner) as acquired:
                if acquired and await self._process_next():
                    continue
            if self.progress and queue.result(self.db, self.owner, job_id) is None:
                self.progress.waiting()
            await asyncio.sleep(0.1)

    def _cancel_pending(self, job_id):
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE ui_jobs SET status='failed', reply=? WHERE id=? AND status='pending'",
                ("Задача отменена.", job_id),
            )

    def _belongs_to_live_process(self):
        """Первая в очереди задача ждёт подтверждений в другом работающем процессе."""
        with self.db.transaction() as conn:
            head = conn.execute(
                "SELECT request_id FROM ui_jobs WHERE owner=? AND status='pending' "
                "ORDER BY id LIMIT 1", (self.owner,)
            ).fetchone()
        if head is None:
            return False
        instance = presence.instance_of(head["request_id"])
        return instance not in (None, self.instance) and presence.alive(self.db, instance)

    async def resume(self):
        """Finish waiting work after startup, including items queued by another channel."""
        with queue.worker_lock(self.db, self.owner) as acquired:
            if acquired:
                while await self._process_next():
                    pass

    async def _process_next(self):
        if self._belongs_to_live_process():
            return False
        job = queue.claim(self.db, self.owner)
        if job is None:
            return False
        try:
            await self._run(job)
        except TaskCancelled:
            with self.db.transaction() as conn:
                queue.finish(conn, job["id"],
                             "Задача отменена. Уже выполненные действия не откатываются.",
                             "failed")
        except (LLMError, ValueError) as exc:
            with self.db.transaction() as conn:
                queue.finish(conn, job["id"], str(exc), "failed")
        except Exception:
            log.exception("Failed to process conversation job %s", job["id"])
            with self.db.transaction() as conn:
                queue.finish(conn, job["id"], "Не удалось обработать сообщение.", "failed")
        return True

    async def _context_command(self, job, command):
        """Командам контекста нужен агент, а сжатию — ещё и запрос к модели вне транзакции."""
        with self.db.transaction() as conn:
            session_id = active_session(conn, self.owner)
            history = load_history(conn, self.owner, session_id)
        permissions = TaskPermissions(self.owner, job["id"], job["channel"])
        try:
            agent = self.agent_factory(self.db, self.owner, [], permissions)
            agent.history[:] = history
            if command == "/context":
                reply, changed = context_report(session_id, agent.context_usage()), False
            else:
                if self.progress:
                    self.progress.note("Сжимаю контекст")
                result = await agent.compact()
                changed = result is not None
                reply = (f"Контекст сессии #{session_id} сжат: ~{_number(result.tokens_before)} → "
                         f"~{_number(result.tokens_after)} токенов (только диалог)." if changed
                         else "Сжимать нечего: сейчас это не уменьшит историю.")
        finally:
            permissions.close()
        with self.db.transaction() as conn:
            if changed:
                save_history(conn, self.owner, session_id, agent.history)
            queue.finish(conn, job["id"], reply)

    async def _run(self, job):
        text = job["input"]
        words = text.split(maxsplit=1)
        if words[0].lower() in CONTEXT_COMMANDS:
            await self._context_command(job, words[0].lower())
            return
        with self.db.transaction() as conn:
            if text.startswith("/"):
                reply = command_reply(conn, self.owner, text)
                queue.finish(conn, job["id"], reply)
                return
            session_id = active_session(conn, self.owner)
            history = load_history(conn, self.owner, session_id)

        pending = []
        ui = self.approval_ui if job["channel"] == self.approval_channel else None
        if ui is not None and presence.instance_of(job["request_id"]) != self.instance:
            ui = ui.without_bypass()  # задачу из очереди этот пользователь сейчас не вводил
        permissions = TaskPermissions(self.owner, job["id"], job["channel"], ui, text)
        try:
            agent = self.agent_factory(self.db, self.owner, pending, permissions)
            agent.history[:] = history
            if self.progress:
                self.progress.attach(agent, job["channel"])
            reply = await agent.run(text)
        finally:
            permissions.close()
        if permissions.unsupported:  # отказ должен дойти до человека, а не только до модели
            folders = "\n".join(str(folder) for folder in permissions.unsupported)
            reply += ("\n\nДоступ к папкам вне рабочего каталога из этого канала пока не "
                      f"поддерживается, запустите задачу в CLI:\n{folders}")
        with self.db.transaction() as conn:
            save_history(conn, self.owner, session_id, agent.history)
            for fact in pending:
                remember(conn, self.owner, fact)
            queue.finish(conn, job["id"], reply)
