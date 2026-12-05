"""Строка состояния, пока агент работает: что происходит и сколько уже идёт.

Всё выполняется в потоке event loop, поэтому во время `input()` в вопросе о
разрешении строка не перерисовывается. Перед любым другим выводом вызывайте `clear()`.
"""
import asyncio
import json
import shutil
import sys
import time
from contextlib import asynccontextmanager

from interfaces.cli.approval import visible

_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_PLAIN_FRAMES = "|/-\\"
_CHANNELS = {"telegram": "Задача из Telegram. "}
# инструмент → (что происходит, какой аргумент показать)
_TOOLS = {
    "read_file": ("Читаю файл", "path"),
    "write_file": ("Записываю файл", "path"),
    "edit_file": ("Изменяю файл", "path"),
    "list_dir": ("Смотрю папку", "path"),
    "shell": ("Выполняю команду", "command"),
    "read_skill": ("Читаю навык", "name"),
    "remember_fact": ("Запоминаю", "text"),
    "recall_facts": ("Ищу в памяти", "query"),
}


def describe(name, arguments):
    title, key = _TOOLS.get(name, (f"Выполняю {name}", None))
    try:
        value = json.loads(arguments or "{}").get(key)
    except (ValueError, AttributeError):
        value = None
    if not isinstance(value, str) or not value.strip():
        return title
    return f"{title}: {value.strip().splitlines()[0]}"


def _write_stdout(text):
    sys.stdout.write(text)
    sys.stdout.flush()


class Status:
    def __init__(self, enabled=False, write=_write_stdout, columns=None, delay=0.2, interval=0.1):
        self.enabled = enabled
        self._write = write
        self._columns = columns or (lambda: shutil.get_terminal_size().columns)
        self._delay = delay  # мгновенные команды не должны мигать индикатором
        self._interval = interval
        self._text = ""
        self._prefix = ""
        self._shown = False
        self._started = 0.0
        self._frame = 0
        try:
            _FRAMES.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
            self._frames = _FRAMES
        except (UnicodeError, LookupError):
            self._frames = _PLAIN_FRAMES

    @asynccontextmanager
    async def working(self):
        """Показывать состояние, пока выполняется блок."""
        if not self.enabled:
            yield
            return
        self._text, self._prefix = "Думаю", ""
        self._started = time.monotonic()
        task = asyncio.create_task(self._animate())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self.clear()

    def attach(self, agent, channel):
        """Следить за агентом, который сейчас выполняет задачу."""
        self._prefix = _CHANNELS.get(channel, "")
        self._text = "Думаю"
        agent.on_event = self._tool
        agent.on_compaction = lambda result: self._set("Сжал историю, думаю")

    def waiting(self):
        """Очередь занята другим процессом."""
        self._prefix = ""
        self._set("Жду своей очереди")

    def clear(self):
        if self._shown:
            self._write("\r\x1b[2K")
            self._shown = False

    def _tool(self, event):
        self._set(describe(event.name, event.arguments) if event.result is None else "Думаю")

    def _set(self, text):
        self._text = text
        if self._shown:
            self._draw()

    async def _animate(self):
        await asyncio.sleep(self._delay)
        while True:
            self._frame += 1
            self._draw()
            await asyncio.sleep(self._interval)

    def _draw(self):
        frame = self._frames[self._frame % len(self._frames)]
        elapsed = f" · {int(time.monotonic() - self._started)} с"
        text = visible(self._prefix + self._text)
        # строка не должна переноситься, иначе её не стереть; запас на широкие символы
        room = max(self._columns() - len(elapsed) - 4, 1)
        if len(text) > room:
            text = text[:room - 1] + "…"
        self._write(f"\r\x1b[2K{frame} {text}{elapsed}")
        self._shown = True
