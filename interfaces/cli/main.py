"""Run with python -m interfaces.cli.main."""
import asyncio

from interfaces.cli.approval import TerminalApproval
from interfaces.service import ConversationService
from shared.config import database_path, owner_id
from shared.db import Database
from skills.reminders import start_reminders


async def chat(service):
    scheduler = start_reminders(service.db, service.owner)
    try:
        await service.resume()
        print("Персональный ассистент. /help — команды, /exit — выход.")
        while True:
            try:
                text = input("Вы: ").strip()
            except EOFError:
                break
            if text in ("/exit", "/quit"):
                break
            if text:
                print(await service.submit("cli", text))
    finally:
        await scheduler.stop()


def main():
    try:
        service = ConversationService(Database(database_path()), owner_id(),
                                      approval_ui=TerminalApproval())
        asyncio.run(chat(service))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
