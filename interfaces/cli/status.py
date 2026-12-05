"""Ход работы агента: строка состояния, шаги и рассуждения модели.

Всё выполняется в потоке event loop, поэтому во время `input()` в вопросе о
разрешении строка не перерисовывается. Перед любым другим выводом вызывайте `clear()`.
"""
import asyncio
import json
import os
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
        self._thought = ""  # ещё не выведенный хвост рассуждений
        self._written = 0  # символов ответа получено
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
        self._thought, self._written = "", 0
        task = asyncio.create_task(self._animate())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self._flush_thought()
            self.clear()

    def attach(self, agent, channel):
        """Следить за агентом, который сейчас выполняет задачу."""
        self._prefix = _CHANNELS.get(channel, "")
        self._text = "Думаю"
        agent.on_event = self._tool
        agent.on_compacting = lambda active: self._set("Сжимаю контекст" if active else "Думаю")
        agent.on_compaction = lambda result: self._log(
            f"  ⟳ контекст сжат: ~{result.tokens_before} → ~{result.tokens_after} токенов"
        )
        if self.enabled and hasattr(agent.llm, "on_delta"):
            agent.llm.on_delta = self._delta

    def note(self, text):
        self._set(text)

    def waiting(self):
        """Очередь занята другим процессом."""
        self._prefix = ""
        self._set("Жду своей очереди")

    def clear(self):
        if self._shown:
            self._write("\r\x1b[2K")
            self._shown = False

    def _tool(self, event):
        self._flush_thought()
        self._written = 0
        if event.result is None:
            step = describe(event.name, event.arguments)
            self._log(f"  • {step}")
            self._set(step)
            return
        if event.result.startswith("Error:") or '"permission_denied"' in event.result:
            self._log("    ✗ не выполнено")
        self._set("Думаю")

    def _delta(self, kind, text):
        """Фрагмент ответа модели: рассуждения печатаются, ответ только считается."""
        if kind != "reasoning":
            self._flush_thought()
            self._written += len(text)
            self._set(f"Пишу ответ: {self._written} симв.")
            return
        self._thought += text
        room = self._room()
        while "\n" in self._thought or len(self._thought) > room:
            line, newline, rest = self._thought.partition("\n")
            if len(line) > room:  # перенос по словам
                cut = line.rfind(" ", 1, room + 1)
                cut = cut if cut > 0 else room
                line, rest = line[:cut], line[cut:].lstrip() + newline + rest
            self._thought = rest
            self._log_thought(line)
        self._set(f"Думаю: {self._thought}" if self._thought.strip() else "Думаю")

    def _flush_thought(self):
        line, self._thought = self._thought, ""
        self._log_thought(line)

    def _log_thought(self, line):
        if line.strip():
            self._log(f"  │ {line.rstrip()}", dim=True)

    def _room(self):
        return max(self._columns() - 6, 10)

    def _log(self, line, dim=False):
        """Строка, остающаяся на экране над индикатором."""
        if not self.enabled:
            return
        text = visible(line)
        if len(text) > self._columns() * 2:
            text = text[:self._columns() * 2 - 1] + "…"
        if dim and "NO_COLOR" not in os.environ:
            text = f"\x1b[2m{text}\x1b[0m"
        self.clear()
        self._write(text + "\n")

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
