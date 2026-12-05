"""Файловые инструменты с доступом вне workspace по разрешению пользователя."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

from core.permissions import READ, WRITE, AccessController, Location, PermissionDenied
from core.tools.base import Tool, ToolError
from core.tools.fs import EditFileTool, ListDirTool, ReadFileTool, Workspace, WriteFileTool

# инструмент → (нужные виды доступа, действие для приглашения)
_RULES: dict[type, tuple[tuple[str, ...], str]] = {
    ReadFileTool: ((READ,), "прочитать"),
    WriteFileTool: ((WRITE,), "создать"),
    EditFileTool: ((READ, WRITE), "изменить"),  # поиск по тексту — тоже чтение
    ListDirTool: ((READ,), "показать содержимое папки"),
}

_OUTSIDE_HINT = (
    " To work outside the workspace pass an absolute path; "
    "the application will ask the user for permission."
)


class _Approved(Workspace):
    """Workspace, в котором доступен ровно один уже проверенный путь."""

    def __init__(self, access: AccessController, path: str, location: Location) -> None:
        self.root = access.workspace.root
        self._access = access
        self._path = path
        self._location = location

    def resolve(self, path: str) -> Path:
        self._access.unchanged(self._path, self._location)
        return self._location.target

    def relative(self, path: Path) -> str:
        if path.is_relative_to(self.root):
            return path.relative_to(self.root).as_posix()
        return str(path)

    def hidden(self, path: Path) -> bool:
        return not path.is_relative_to(self.root) and self._access.private.covers(path)


class GuardedFsTool(Tool):
    def __init__(self, inner: type, access: AccessController) -> None:
        self._inner = inner
        self._access = access
        self._needs, self._verb = _RULES[inner]
        self.name = inner.name
        self.description = inner.description + _OUTSIDE_HINT
        self.parameters = copy.deepcopy(inner.parameters)
        self.parameters["properties"]["path"]["description"] = (
            "Path relative to the workspace root, or an absolute path outside it"
        )

    async def execute(self, path: str = ".", **kwargs: Any) -> str:
        writes = WRITE in self._needs
        try:
            result, target = await self._run(path, kwargs)
        except PermissionDenied:
            raise
        except Exception as exc:
            if writes:
                self._access.permissions.report(False, f"Не удалось записать {path}: {exc}")
            raise
        if writes:
            self._access.permissions.report(True, f"Записан файл: {target}")
        return result

    async def _run(self, path: str, kwargs: dict[str, Any]) -> tuple[str, Path]:
        directory = self._inner is ListDirTool
        verb = self._verb
        if self._inner is WriteFileTool and self._access.locate(path).target.exists():
            verb = "перезаписать"
        # до вопроса: иначе для каталога вместо файла спросили бы доступ к его родителю
        if not directory and self._access.check(path, self._needs).target.is_dir():
            raise ToolError(f"path is a directory: {path}")
        location = await self._access.authorize(path, self._needs, verb, directory)
        tool = self._inner(_Approved(self._access, path, location))
        result = await asyncio.to_thread(tool.execute, path=path, **kwargs)
        return result, location.target


def create_guarded_fs_tools(access: AccessController) -> list[Tool]:
    return [GuardedFsTool(inner, access) for inner in _RULES]
