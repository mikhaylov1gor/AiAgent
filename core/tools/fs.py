"""Инструменты файловой системы, ограниченные рабочей директорией (workspace)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from core.tools.base import Tool, ToolError

MAX_FILE_BYTES = 2_000_000
MAX_READ_CHARS = 30_000
IGNORED_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".idea", ".pytest_cache"}


def is_protected(part: str) -> bool:
    """Секреты и служебные файлы git недоступны модели."""
    name = part.lower()  # на macOS файловая система регистронезависима
    if os.name == "nt":  # Windows отбрасывает точки и пробелы в конце, «:» — поток NTFS
        name = name.split(":")[0].rstrip(". ")
    if name == ".env.example":
        return False
    return name == ".git" or name == ".env" or name.startswith(".env.")


class Workspace:
    """Корень, за пределы которого инструменты выйти не могут.

    Это защита от ошибок модели, а не полноценная песочница.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ValueError(f"Workspace не является директорией: {self.root}")

    def resolve(self, path: str) -> Path:
        # resolve() раскрывает `..` и симлинки до проверки границ
        try:
            target = (self.root / path).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError(f"invalid path '{path}': {exc}") from exc
        if not target.is_relative_to(self.root):
            raise ToolError(f"path '{path}' is outside the workspace")
        if any(is_protected(part) for part in target.relative_to(self.root).parts):
            raise ToolError(f"access to '{path}' is forbidden")
        return target

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def hidden(self, path: Path) -> bool:
        """Что не показывать при перечислении каталога."""
        return False


def _is_link(entry: "os.DirEntry[str]") -> bool:
    """Симлинк или Windows junction: `is_symlink()` junction не распознаёт."""
    if entry.is_symlink():
        return True
    if os.name != "nt":
        return False
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _read_text(target: Path, path: str) -> str:
    if not target.exists():
        raise ToolError(f"file not found: {path}")
    if not target.is_file():
        raise ToolError(f"not a file: {path}")
    if target.stat().st_size > MAX_FILE_BYTES:
        raise ToolError(f"file is larger than {MAX_FILE_BYTES} bytes: {path}")
    data = target.read_bytes()  # bytes, чтобы не терять переводы строк CRLF
    if b"\x00" in data:
        raise ToolError(f"binary file: {path}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError(f"file is not valid UTF-8: {path}") from exc


class _FsTool(Tool):
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace


class ReadFileTool(_FsTool):
    name = "read_file"
    description = (
        "Read a UTF-8 text file from the workspace. "
        "Use offset and limit to page through large files."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root"},
            "offset": {"type": "integer", "description": "First line to read, 1-based"},
            "limit": {"type": "integer", "description": "Maximum number of lines to read"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }

    def execute(self, path: str, offset: int = 1, limit: int | None = None) -> str:
        if offset < 1 or (limit is not None and limit < 1):
            raise ToolError("offset and limit must be positive")
        lines = _read_text(self.workspace.resolve(path), path).splitlines(keepends=True)
        if not lines:
            return "[empty file]"
        if offset > len(lines):
            raise ToolError(f"offset {offset} is beyond end of file ({len(lines)} lines)")

        end = len(lines) if limit is None else min(len(lines), offset - 1 + limit)
        chunk: list[str] = []
        size = 0
        for line in lines[offset - 1 : end]:
            if chunk and size + len(line) > MAX_READ_CHARS:
                break
            chunk.append(line)
            size += len(line)

        text = "".join(chunk)
        if len(text) > MAX_READ_CHARS:  # одна очень длинная строка
            text = text[:MAX_READ_CHARS] + "\n[line truncated]"
        last = offset + len(chunk) - 1
        if offset > 1 or last < len(lines):
            separator = "" if text.endswith("\n") else "\n"
            text += f"{separator}[lines {offset}-{last} of {len(lines)}]"
        return text


class WriteFileTool(_FsTool):
    name = "write_file"
    description = (
        "Create a file or completely overwrite an existing one. "
        "Parent directories are created automatically. Prefer edit_file for small changes."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root"},
            "content": {"type": "string", "description": "Full new content of the file"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }

    def execute(self, path: str, content: str) -> str:
        target = self.workspace.resolve(path)
        if target.is_dir():
            raise ToolError(f"path is a directory: {path}")
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ToolError(f"content is larger than {MAX_FILE_BYTES} bytes")
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        action = "Overwrote" if existed else "Created"
        return f"{action} {self.workspace.relative(target)} ({len(data)} bytes)"


class EditFileTool(_FsTool):
    name = "edit_file"
    description = (
        "Edit a file by exact search and replace. old_string must match the file exactly, "
        "including whitespace, and must be unique unless replace_all is true."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root"},
            "old_string": {"type": "string", "description": "Exact text to find"},
            "new_string": {"type": "string", "description": "Replacement text"},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence"},
        },
        "required": ["path", "old_string", "new_string"],
        "additionalProperties": False,
    }

    def execute(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        if not old_string:
            raise ToolError("old_string must not be empty")
        if old_string == new_string:
            raise ToolError("old_string and new_string are identical")
        target = self.workspace.resolve(path)
        text = _read_text(target, path)

        # Модель обычно присылает "\n", даже если в файле CRLF
        if old_string not in text and "\r\n" in text:
            old_string = old_string.replace("\r\n", "\n").replace("\n", "\r\n")
            new_string = new_string.replace("\r\n", "\n").replace("\n", "\r\n")

        count = text.count(old_string)
        if count == 0:
            raise ToolError("old_string not found; read the file and copy the text exactly")
        if count > 1 and not replace_all:
            raise ToolError(
                f"old_string occurs {count} times; add surrounding context or set replace_all"
            )
        data = text.replace(old_string, new_string).encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ToolError(f"result is larger than {MAX_FILE_BYTES} bytes")
        target.write_bytes(data)
        return f"Edited {self.workspace.relative(target)}: {count} replacement(s)"


class ListDirTool(_FsTool):
    name = "list_dir"
    description = "List a directory recursively as an indented tree. Directories end with '/'."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Directory relative to the workspace root"},
            "max_depth": {"type": "integer", "description": "Recursion depth, default 3"},
        },
        "additionalProperties": False,
    }

    max_entries = 500

    def execute(self, path: str = ".", max_depth: int = 3) -> str:
        if max_depth < 1:
            raise ToolError("max_depth must be positive")
        target = self.workspace.resolve(path)
        if not target.exists():
            raise ToolError(f"directory not found: {path}")
        if not target.is_dir():
            raise ToolError(f"not a directory: {path}")

        label = self.workspace.relative(target)
        lines = [f"{label}/"]
        truncated = self._walk(target, 1, max_depth, lines)
        if len(lines) == 1:
            lines.append("  [empty]")
        if truncated:
            lines.append(f"[stopped after {self.max_entries} entries; list a subdirectory]")
        return "\n".join(lines)

    def _walk(self, directory: Path, depth: int, max_depth: int, lines: list[str]) -> bool:
        """Дописывает дерево в lines. Возвращает True, если упёрлись в лимит."""
        indent = "  " * depth
        try:
            entries = sorted(
                os.scandir(directory),
                key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()),
            )
        except OSError as exc:
            lines.append(f"{indent}[unreadable: {exc.strerror}]")
            return False

        for entry in entries:
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_protected(entry.name) or (is_dir and entry.name in IGNORED_DIRS):
                continue
            if self.workspace.hidden(Path(entry.path)):
                continue
            if len(lines) > self.max_entries:
                return True
            if _is_link(entry):  # по ссылкам не ходим: циклы и выход из дерева
                lines.append(f"{indent}{entry.name}@")
            elif is_dir:
                lines.append(f"{indent}{entry.name}/")
                if depth < max_depth:
                    if self._walk(Path(entry.path), depth + 1, max_depth, lines):
                        return True
            else:
                lines.append(f"{indent}{entry.name}")
        return False


def create_fs_tools(workspace: Workspace) -> list[Tool]:
    tools: list[Any] = [ReadFileTool, WriteFileTool, EditFileTool, ListDirTool]
    return [cls(workspace) for cls in tools]
