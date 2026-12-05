"""Запуск скиллов из терминала: печать любых символов и короткие сообщения об ошибках."""

from __future__ import annotations

import sys
from typing import Callable

from core.tools.base import ToolError


def run(command: Callable, argv: list[str] | None = None) -> None:
    """Выполнить command(argv); ошибка инструмента — одна строка вместо traceback."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        command(argv)
    except ToolError as exc:
        raise SystemExit(f"Error: {exc}") from None
