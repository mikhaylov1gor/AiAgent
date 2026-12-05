"""Private owner-only Telegram interface. Install interfaces/telegram/requirements.txt."""
import asyncio
import os

from interfaces.service import ConversationService
from shared.config import database_path, owner_id
from shared.db import Database
from skills.reminders import start_reminders


def reply_chunks(text):
    # Keep each piece below Telegram's limit even with supplementary Unicode characters.
    chunk = []
    units = 0
    for char in text or "(пустой ответ)":
        size = 2 if ord(char) > 0xffff else 1
        if units + size > 4096:
            yield "".join(chunk)
            chunk, units = [], 0
        chunk.append(char)
        units += size
    if chunk:
        yield "".join(chunk)


async def handle_message(message, service):
    sender = message.from_user
    if (message.chat.type != "private" or sender is None or sender.is_bot
            or str(sender.id) != service.owner):
        return
    if not message.text:
        await message.answer("Пришлите текстовое сообщение.")
        return
    request_id = f"{message.chat.id}:{message.message_id}"
    answer = await service.submit("telegram", message.text, request_id)
    for chunk in reply_chunks(answer):
        await message.answer(chunk)


async def main():
    from aiogram import Bot, Dispatcher
    from aiogram.types import Message

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    owner = owner_id()
    if not token or not owner.isascii() or not owner.isdigit() or int(owner) < 1:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN и числовой ASSISTANT_OWNER_ID владельца.")
    service = ConversationService(Database(database_path()), owner)
    await service.resume()
    scheduler = start_reminders(service.db, owner)
    dispatcher = Dispatcher()

    @dispatcher.message()
    async def on_message(message: Message):
        await handle_message(message, service)

    try:
        async with Bot(token=token) as bot:
            await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False,
                                           allowed_updates=["message"])
    finally:
        await scheduler.stop()


if __name__ == "__main__":
    asyncio.run(main())
