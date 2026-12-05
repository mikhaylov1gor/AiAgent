"""Инструмент shell: решение о запуске принимает Core, исполняет адаптер Infra.

Модель называет только команду, оболочку, тайм-аут, папку и нужна ли запись.
Канонический путь хоста, режим монтирования и одобрение формирует приложение.
Своего Docker-раннера здесь нет.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from pathlib import Path
from typing import Any, Optional

from core.permissions import READ, WRITE, AccessController, ShellRequest
from core.tools.base import Tool, ToolError

SHELLS = ("bash", "pwsh")
MAX_TIMEOUT = 120


class ShellExecutor:
    """Контракт с Infra.

    `execute` получает `ShellRequest` и возвращает JSON-совместимый результат.
    Может быть обычным методом или `async def`. Адаптер обязан смонтировать
    `request.host_dir` как /workspace в режиме `request.mode`, запустить
    `request.command` без изменений в `request.shell` с `request.timeout`.
    """

    def execute(self, request: ShellRequest) -> Any:
        raise NotImplementedError


class ShellTool(Tool):
    name = "shell"
    description = (
        "Run a Bash or PowerShell 7 command in an offline Linux container. The chosen folder "
        "is mounted at /workspace; use paths relative to it. Without 'folder' it is your "
        "workspace. For any other folder the application asks the user to approve every run."
    )
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "shell": {"type": "string", "enum": list(SHELLS)},
            "timeout": {"type": "integer", "description": "Seconds, 1-120, default 30"},
            "folder": {"type": "string", "description": "Folder the command works in"},
            "changes_files": {
                "type": "boolean",
                "description": "Set true only if the command must modify files in 'folder'",
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    }

    def __init__(self, access: AccessController, executor: ShellExecutor) -> None:
        self._access = access
        self._executor = executor

    async def execute(
        self,
        command: str,
        shell: str = "bash",
        timeout: int = 30,
        folder: Optional[str] = None,
        changes_files: bool = False,
    ) -> Any:
        if not command.strip() or "\x00" in command:
            raise ToolError("command is empty or invalid")
        if shell not in SHELLS or not 1 <= timeout <= MAX_TIMEOUT:
            raise ToolError(f"expected bash or pwsh and a timeout of 1-{MAX_TIMEOUT} seconds")
        path = folder or "."
        location = self._access.check(path, (READ, WRITE))
        if not location.target.is_dir():
            raise ToolError(f"folder does not exist: {path}")

        if location.internal:  # собственный workspace: подтверждение не нужно
            request = ShellRequest(location.target, "rw", shell, command, timeout)
        else:
            if location.target == location.target.parent:
                raise ToolError("a whole drive or filesystem root cannot be mounted")
            if self._access.private.inside(location.target):
                raise ToolError("this folder contains assistant private data and cannot be mounted")
            mode = "rw" if changes_files else "ro"
            request = ShellRequest(location.target, mode, shell, command, timeout)
            identity = _identity(location.target)
            approval = await self._access.permissions.approve_shell(request)
            self._access.unchanged(path, location)
            # адаптер по строке пути не отличит каталог, подменённый другим обычным
            if _identity(location.target) != identity:
                raise ToolError("folder was replaced while waiting for approval; nothing was run")
            approval.consume(request)

        try:
            if inspect.iscoroutinefunction(self._executor.execute):
                return await self._executor.execute(request)
            return await asyncio.to_thread(self._executor.execute, request)
        except Exception as exc:
            if not location.internal:
                self._access.permissions.report(False, f"Команда не выполнена: {exc}")
            raise


def _identity(folder: Path) -> tuple[int, int]:
    try:
        info = os.stat(folder)
    except OSError as exc:
        raise ToolError(f"folder is not accessible: {exc}") from exc
    return info.st_dev, info.st_ino
