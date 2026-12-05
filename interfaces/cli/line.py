"""Строка ввода с переключением режима по Shift+Tab. Только стандартная библиотека.

`input()` не сообщает о нажатии Shift+Tab, поэтому клавиши читаются по одной.
Во время вопроса о разрешении этот редактор не используется.
"""
import codecs
import os
import shutil
import sys
import unicodedata
from contextlib import contextmanager

ENTER, TOGGLE, BACKSPACE, DELETE = "enter", "toggle", "backspace", "delete"
LEFT, RIGHT, HOME, END = "left", "right", "home", "end"
ERASE_LINE, ERASE_WORD, INTERRUPT, EOF = "erase-line", "erase-word", "interrupt", "eof"

_CONTROLS = {
    "\r": ENTER, "\n": ENTER, "\x7f": BACKSPACE, "\x08": BACKSPACE, "\x01": HOME, "\x05": END,
    "\x15": ERASE_LINE, "\x17": ERASE_WORD, "\x03": INTERRUPT, "\x04": EOF,
}
# окончания последовательностей `ESC [` и `ESC O`
_SEQUENCES = {
    "Z": TOGGLE, "D": LEFT, "C": RIGHT, "H": HOME, "F": END,
    "1~": HOME, "7~": HOME, "4~": END, "8~": END, "3~": DELETE,
}


def parse_key(read, pending):
    """Одна клавиша: имя действия, печатный символ или None.

    `read()` возвращает следующий символ, `pending()` — пришло ли продолжение.
    """
    char = read()
    if not char:
        return EOF
    if char == "\x1b":
        if not pending():
            return None
        if read() not in ("[", "O"):
            return None
        sequence = ""
        while pending():
            sequence += read()
            if sequence and "\x40" <= sequence[-1] <= "\x7e":
                break
        return _SEQUENCES.get(sequence)
    if char == "\t":
        return " "
    if char in _CONTROLS:
        return _CONTROLS[char]
    return char if char.isprintable() else None


def _width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _position(text, columns):
    """Строка и колонка курсора после вывода text с переносом по ширине."""
    row = column = 0
    for char in text:
        size = _width(char)
        if column + size > columns:
            row, column = row + 1, 0
        column += size
    if column >= columns:
        row, column = row + 1, 0
    return row, column


class LineEditor:
    def __init__(self, write, columns):
        self._write = write
        self._columns = columns
        self._row = 0  # на какой строке ввода стоит курсор

    def edit(self, next_key, label, toggle):
        """`label()` возвращает (видимый текст, он же с цветом)."""
        text, cursor = "", 0
        self._row = 0
        self._draw(label, text, cursor)
        while True:
            key = next_key()
            if key == ENTER:
                self._draw(label, text, len(text))
                self._write("\r\n")
                return text
            if key == INTERRUPT:
                self._draw(label, text, len(text))
                self._write("^C\r\n")
                raise KeyboardInterrupt
            if key == EOF and not text:
                self._write("\r\n")
                raise EOFError
            if key == TOGGLE:
                toggle()
            elif key == LEFT:
                cursor = max(cursor - 1, 0)
            elif key == RIGHT:
                cursor = min(cursor + 1, len(text))
            elif key == HOME:
                cursor = 0
            elif key == END:
                cursor = len(text)
            elif key == BACKSPACE and cursor:
                text, cursor = text[:cursor - 1] + text[cursor:], cursor - 1
            elif key in (DELETE, EOF):
                text = text[:cursor] + text[cursor + 1:]
            elif key == ERASE_LINE:
                text, cursor = text[cursor:], 0
            elif key == ERASE_WORD:
                start = len(text[:cursor].rstrip())
                start = text.rfind(" ", 0, start) + 1
                text, cursor = text[:start] + text[cursor:], start
            elif key and len(key) == 1:
                text, cursor = text[:cursor] + key + text[cursor:], cursor + 1
            else:
                continue
            self._draw(label, text, cursor)

    def _draw(self, label, text, cursor):
        plain, styled = label()
        columns = max(self._columns(), 2)
        end_row, end_column = _position(plain + text, columns)
        row, column = _position(plain + text[:cursor], columns)
        output = f"\x1b[{self._row}A" if self._row else ""
        output += "\r\x1b[J" + styled + text
        if end_row and not end_column:
            output += "\r\n"  # терминал откладывает перенос после последней колонки
        if end_row > row:
            output += f"\x1b[{end_row - row}A"
        output += "\r" + (f"\x1b[{column}C" if column else "")
        self._row = row
        self._write(output)


@contextmanager
def _posix_keys():
    import select
    import termios

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    raw = termios.tcgetattr(fd)
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    raw[6][termios.VMIN], raw[6][termios.VTIME] = 1, 0

    def read():
        # по одному байту и без буфера: вставленные следующие строки остаются в ядре,
        # и вопрос о разрешении может их отбросить
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            byte = os.read(fd, 1)
            if not byte:
                return ""
            char = decoder.decode(byte)
            if char:
                return char[0]

    def pending():
        return bool(select.select([fd], [], [], 0.05)[0])

    # TCSADRAIN, а не TCSAFLUSH: набранное заранее не теряется
    termios.tcsetattr(fd, termios.TCSADRAIN, raw)
    try:
        yield lambda: parse_key(read, pending)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


_WINDOWS_KEYS = {"\x0f": TOGGLE, "K": LEFT, "M": RIGHT, "G": HOME, "O": END, "S": DELETE}


def parse_windows_key(read):
    char = read()
    if char in ("\x00", "\xe0"):
        return _WINDOWS_KEYS.get(read())
    if char == "\x1a":
        return EOF
    if char == "\x1b":
        return None
    if char == "\t":
        return " "
    if char in _CONTROLS:
        return _CONTROLS[char]
    if "\ud800" <= char <= "\udbff":  # пара UTF-16 приходит двумя вызовами
        return (char + read()).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return char if char.isprintable() else None


@contextmanager
def _windows_keys():
    import msvcrt

    yield lambda: parse_windows_key(msvcrt.getwch)


def _enable_windows_ansi():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetStdHandle.restype = wintypes.HANDLE
    handle = kernel.GetStdHandle(-11)  # стандартный вывод
    mode = wintypes.DWORD()
    if not kernel.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode)):
        return False
    return bool(kernel.SetConsoleMode(wintypes.HANDLE(handle), mode.value | 0x0004))


def available():
    """Можно ли читать клавиши. Иначе CLI остаётся на input() без переключения."""
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.environ.get("TERM") == "dumb":
            return False
        if sys.platform == "win32":
            return _enable_windows_ansi()
        import termios
        termios.tcgetattr(sys.stdin.fileno())
        return True
    except Exception:  # termios.error не наследуется от OSError
        return False


def read_line(label, toggle):
    def write(text):
        sys.stdout.write(text)
        sys.stdout.flush()

    editor = LineEditor(write, lambda: shutil.get_terminal_size().columns)
    with (_windows_keys if sys.platform == "win32" else _posix_keys)() as next_key:
        return editor.edit(next_key, label, toggle)
