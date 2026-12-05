"""Разрешения одной задачи на доступ к папкам вне workspace и на запуск shell.

Задача — одна пользовательская реплика. Разрешения живут только в памяти
объекта `TaskPermissions`: они не сохраняются и исчезают вместе с задачей.
Выдать доступ может только `ApprovalUI`, то есть выбор человека. Аргументы
tool call и ответы модели на решение не влияют.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from core.tools.base import StructuredToolError, ToolError
from core.tools.fs import Workspace, is_protected

READ = "read"
WRITE = "write"

_WINDOWS_PATH = re.compile(r"^([A-Za-z]:|\\\\)")


class TaskCancelled(BaseException):
    """Пользователь отменил задачу в приглашении.

    Наследуется от BaseException, чтобы реестр инструментов не превратил отмену
    в обычную ошибку инструмента.
    """


class PermissionDenied(StructuredToolError):
    """Структурированный отказ: модель получает JSON, а не текст ошибки."""

    def __init__(self, reason: str, access: str, folder: Path, message: str) -> None:
        self.payload = {
            "status": "denied",
            "error": "permission_denied",
            "reason": reason,
            "access": access,
            "folder": str(folder),
            "message": message,
        }
        super().__init__(json.dumps(self.payload, ensure_ascii=False))


@dataclass(frozen=True)
class FolderRequest:
    owner: str
    task_id: int
    access: str  # READ или WRITE
    folder: Path  # канонический абсолютный путь
    action: str  # первое действие, например «создать index.html»
    folder_exists: bool


@dataclass(frozen=True)
class ShellRequest:
    """Параметры одного запуска. Это же — контракт с адаптером Infra.

    `host_dir` и `mode` формирует приложение. В контейнере каталог `host_dir`
    должен быть доступен как /workspace.
    """

    host_dir: Path
    mode: str  # "ro" или "rw"
    shell: str  # "bash" или "pwsh"
    command: str  # передаётся без изменений
    timeout: int


@dataclass(frozen=True)
class ShellPrompt:
    owner: str
    task_id: int
    request: ShellRequest


class ApprovalUI:
    """Канал, в котором человек принимает решения.

    Разрешением считается только возвращённое значение `True`.
    """

    async def confirm_folder(self, request: FolderRequest) -> bool:
        raise NotImplementedError

    async def confirm_shell(self, prompt: ShellPrompt) -> bool:
        raise NotImplementedError

    def report(self, ok: bool, message: str) -> None:
        """Сообщить пользователю итог операции записи."""

    def without_bypass(self) -> "ApprovalUI":
        """Тот же канал, но с обязательным вопросом — для чужих задач из очереди."""
        return self


class ShellApproval:
    """Одноразовое одобрение конкретного запуска."""

    def __init__(self, permissions: "TaskPermissions", request: ShellRequest) -> None:
        self._permissions = permissions
        self._request = request
        self._used = False

    def consume(self, request: ShellRequest) -> None:
        if self._used or self._permissions.closed or request != self._request:
            raise ToolError("shell approval is not valid for this run")
        self._used = True


class TaskPermissions:
    def __init__(
        self,
        owner: str,
        task_id: int,
        channel: str,
        ui: Optional[ApprovalUI] = None,
        request_text: str = "",
    ) -> None:
        self.owner = owner
        self.task_id = task_id
        self.channel = channel
        self.request_text = request_text
        self.closed = False
        self.unsupported: list[Path] = []  # отказы из-за канала без подтверждений
        self._ui = ui
        self._granted: dict[str, set[Path]] = {READ: set(), WRITE: set()}
        self._aliases: dict[str, set[Path]] = {READ: set(), WRITE: set()}
        self._denied: dict[str, set[Path]] = {READ: set(), WRITE: set()}
        self._denied_runs: set[ShellRequest] = set()

    def close(self) -> None:
        """Задача завершена: все разрешения истекают."""
        self.closed = True
        for store in (self._granted, self._aliases, self._denied):
            for roots in store.values():
                roots.clear()
        self._denied_runs.clear()

    def covers(self, access: str, target: Path) -> bool:
        return any(target.is_relative_to(root) for root in self._granted[access])

    def names_granted_tree(self, access: str, lexical: Path) -> bool:
        """Путь записан как лежащий внутри разрешённого дерева (до раскрытия ссылок)."""
        roots = self._granted[access] | self._aliases[access]
        return any(lexical.is_relative_to(root) for root in roots)

    async def require_folder(
        self, access: str, target: Path, folder: Path, alias: Path, action: str
    ) -> None:
        self._require_open(access, folder)
        # отказ сильнее более позднего согласия на вышележащую папку
        if any(target.is_relative_to(denied) for denied in self._denied[access]):
            raise PermissionDenied(
                "already_declined", access, folder,
                "The user already declined this access in the current task. Do not retry.",
            )
        if self.covers(access, target):
            return
        ui = self._require_ui(access, folder)
        request = FolderRequest(
            self.owner, self.task_id, access, folder, action, folder.is_dir()
        )
        if await ui.confirm_folder(request) is not True:
            self._denied[access].add(folder)
            raise PermissionDenied(
                "user_declined", access, folder,
                "The user declined access. Do not retry; continue without it or explain.",
            )
        self._require_open(access, folder)
        self._granted[access].add(folder)
        self._aliases[access].add(alias)

    async def approve_shell(self, request: ShellRequest) -> ShellApproval:
        """Спрашивает каждый раз: согласие не переносится на следующий запуск."""
        self._require_open("shell", request.host_dir)
        if request in self._denied_runs:
            raise PermissionDenied(
                "already_declined", "shell", request.host_dir,
                "The user already declined this command in the current task. Do not retry.",
            )
        ui = self._require_ui("shell", request.host_dir)
        if await ui.confirm_shell(ShellPrompt(self.owner, self.task_id, request)) is not True:
            self._denied_runs.add(request)
            raise PermissionDenied(
                "user_declined", "shell", request.host_dir,
                "The user declined this command. Do not retry it.",
            )
        self._require_open("shell", request.host_dir)
        return ShellApproval(self, request)

    def report(self, ok: bool, message: str) -> None:
        if self._ui is not None:
            self._ui.report(ok, message)

    def _require_open(self, access: str, folder: Path) -> None:
        if self.closed:
            raise PermissionDenied("task_finished", access, folder, "The task is finished.")

    def _require_ui(self, access: str, folder: Path) -> ApprovalUI:
        if self._ui is None:
            if folder not in self.unsupported:
                self.unsupported.append(folder)
            raise PermissionDenied(
                "channel_unsupported", access, folder,
                f"Access outside the workspace cannot be approved from the '{self.channel}' "
                "channel in this version. Tell the user to run the task in the CLI.",
            )
        return self._ui


class PrivateData:
    """Служебные данные ассистента: недоступны даже с согласия пользователя."""

    def __init__(self, directories: tuple[Path, ...] = (), database: Optional[Path] = None) -> None:
        self.directories = tuple(Path(d).resolve() for d in directories)
        self.database = Path(database).resolve() if database else None

    def covers(self, target: Path) -> bool:
        chain = (target, *target.parents)
        if any(_same(item, root) for root in self.directories for item in chain):
            return True
        if self.database is None:
            return False
        # сама база, её журналы и файлы блокировок рядом с ней
        prefix = f"{self.database.stem}.".casefold()
        return target.name.casefold().startswith(prefix) and _same(
            target.parent, self.database.parent
        )

    def inside(self, folder: Path) -> bool:
        """Есть ли служебные данные внутри каталога (важно для монтирования)."""
        items = [*self.directories, *([self.database] if self.database else [])]
        return any(_same(part, folder) for item in items for part in (item, *item.parents))


def _same(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:  # учитывает регистронезависимые ФС и альтернативные пути
        return os.path.samefile(left, right)
    except OSError:
        return False


@dataclass(frozen=True)
class Location:
    lexical: Path  # абсолютный путь до раскрытия ссылок
    target: Path  # канонический путь
    internal: bool  # лежит внутри штатного workspace


class AccessController:
    """Единая проверка путей для файловых инструментов и shell."""

    def __init__(
        self,
        workspace: Workspace,
        permissions: TaskPermissions,
        private: Optional[PrivateData] = None,
    ) -> None:
        self.workspace = workspace
        self.permissions = permissions
        self.private = private or PrivateData()

    def locate(self, path: str) -> Location:
        if not path or "\x00" in path:
            raise ToolError("path is empty or invalid")
        if path == "~" or path.startswith(("~/", "~" + os.sep)):
            path = os.path.expanduser(path)
        elif path.startswith("~"):
            raise _ambiguous(path)
        if os.name == "nt":
            drive, rest = os.path.splitdrive(path)
            if path.startswith(("\\\\?\\", "\\\\.\\")):
                raise ToolError("device paths are not supported")
            # «C:file» и «\file» зависят от текущего диска и каталога процесса
            if (drive and not rest.startswith(("\\", "/"))) or (
                not drive and rest.startswith(("\\", "/"))
            ):
                raise _ambiguous(path)
        elif _WINDOWS_PATH.match(path):
            raise _ambiguous(path)

        absolute = os.path.isabs(path)
        joined = Path(path) if absolute else self.workspace.root / path
        try:
            lexical = Path(os.path.normpath(joined))
            target = joined.resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError(f"invalid path '{path}': {exc}") from exc
        internal = target.is_relative_to(self.workspace.root)
        if not absolute and not lexical.is_relative_to(self.workspace.root):
            raise _ambiguous(path)
        return Location(lexical, target, internal)

    def check(self, path: str, accesses: tuple[str, ...]) -> Location:
        """Запреты, которые не снимаются согласием. Выполняется до вопроса."""
        location = self.locate(path)
        if location.internal:
            parts = location.target.relative_to(self.workspace.root).parts
        else:
            parts = location.target.parts[1:]
            for access in accesses:
                if self.permissions.covers(access, location.target):
                    continue
                if location.lexical.is_relative_to(
                    self.workspace.root
                ) or self.permissions.names_granted_tree(access, location.lexical):
                    raise ToolError(f"path '{path}' leads outside the allowed folder via a link")
        if any(is_protected(part) for part in parts):
            raise ToolError(f"access to '{path}' is forbidden")
        if not location.internal and self.private.covers(location.target):
            raise ToolError(f"access to '{path}' is forbidden: assistant private data")
        return location

    async def authorize(
        self, path: str, accesses: tuple[str, ...], verb: str, directory: bool = False
    ) -> Location:
        """Получить доступ ко всем видам `accesses`. До согласия ничего не читается."""
        location = self.check(path, accesses)
        if location.internal:
            return location
        folder, alias = self.folder_for(location, directory)
        action = verb
        if not directory:
            action = f"{verb} {location.target.relative_to(folder).as_posix()}"
        for access in accesses:
            await self.permissions.require_folder(access, location.target, folder, alias, action)
        self.unchanged(path, location)  # пока ждали ответ, ссылки могли подменить
        return location

    def unchanged(self, path: str, location: Location) -> None:
        if self.locate(path).target != location.target:
            raise ToolError(f"path '{path}' changed while waiting for approval; nothing was done")

    def folder_for(self, location: Location, directory: bool) -> tuple[Path, Path]:
        """Самый узкий каталог, соответствующий просьбе: (канонический, как записан).

        Это каталог самой операции. Если пользователь назвал в сообщении одну из
        вышележащих папок, спрашиваем о ней.
        """
        base = location.target if directory else location.target.parent
        lexical = location.lexical if directory else location.lexical.parent
        folder, alias = base, lexical
        home = Path.home()
        for candidate in (lexical, *lexical.parents):
            if candidate == candidate.parent or candidate == home:
                break
            if _mentions(self.permissions.request_text, candidate):
                resolved = candidate.resolve()
                if location.target.is_relative_to(resolved):
                    folder, alias = resolved, candidate
                break
        if folder == folder.parent:
            raise ToolError("access to a whole drive or filesystem root cannot be granted")
        return folder, alias


def _ambiguous(path: str) -> ToolError:
    return ToolError(
        f"ambiguous path '{path}' on this system: use a path relative to the workspace "
        "or a full absolute path; ask the user to clarify if you are not sure"
    )


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\\", "/")
    return text.casefold() if os.name == "nt" else text


def _mentions(text: str, folder: Path) -> bool:
    """Назван ли в тексте именно этот каталог, а не что-то внутри него."""
    haystack = _normalize(text).replace("~/", _normalize(str(Path.home())) + "/")
    needle = _normalize(str(folder))
    endings = " \t\r\n\"'`»”),;:!?"
    start = haystack.find(needle)
    while start != -1:
        rest = haystack[start + len(needle):]
        if rest.startswith("/"):
            rest = rest[1:]
            if not rest or rest[0] in endings:
                return True
        elif not rest or rest[0] in endings or (rest[0] == "." and rest[1:2].strip() == ""):
            return True
        start = haystack.find(needle, start + 1)
    return False
