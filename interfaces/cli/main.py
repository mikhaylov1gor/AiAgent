"""Run with python -m interfaces.cli.main."""
import asyncio
import os

from interfaces.cli import line
from interfaces.cli.approval import TerminalApproval
from interfaces.cli.status import Status
from interfaces.service import ConversationService
from shared.config import database_path, owner_id
from shared.db import Database
from skills.reminders import start_reminders


PROMPT = "Вы: "
BYPASS_BADGE = "⏵⏵ BYPASS "


def prompt_label(bypass):
    """(видимый текст, текст с цветом) для строки ввода."""
    if not bypass:
        return PROMPT, PROMPT
    badge = BYPASS_BADGE
    if "NO_COLOR" not in os.environ:
        badge = f"\x1b[1;37;41m{BYPASS_BADGE.rstrip()}\x1b[0m "
    return BYPASS_BADGE + PROMPT, badge + PROMPT


def mode_reader(approval):
    """Строка ввода, в которой Shift+Tab переключает режим подтверждений."""
    return lambda: line.read_line(lambda: prompt_label(approval.bypass), approval.toggle_bypass)


def _clear_before(status, sink):
    """Напоминание не должно печататься поверх строки состояния."""
    async def deliver(message):
        status.clear()
        await sink(message)

    return deliver


async def chat(service, read=None, status=None):
    status = status or Status()
    scheduler = start_reminders(service.db, service.owner)
    scheduler.sink = _clear_before(status, scheduler.sink)
    try:
        async with status.working():
            await service.resume()
        print("Персональный ассистент. /help — команды, /exit — выход.")
        if read is not None:
            print("Shift+Tab — режим bypass: доступ к папкам без вопросов. Shell всегда спрашивает.")
        read_message = read or (lambda: input(PROMPT))
        while True:
            try:
                text = (await asyncio.to_thread(read_message)).strip()
            except EOFError:
                break
            if text in ("/exit", "/quit"):
                break
            if text:
                async with status.working():
                    reply = await service.submit("cli", text)
                print(reply)
    finally:
        await scheduler.stop()


def main():
    try:
        terminal = line.available()
        status = Status(enabled=terminal)
        approval = TerminalApproval(before_output=status.clear)
        service = ConversationService(Database(database_path()), owner_id(), approval_ui=approval,
                                      progress=status)
        asyncio.run(chat(service, mode_reader(approval) if terminal else None, status))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
