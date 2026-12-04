"""Навыки в формате SKILL.md.

Структура папки:

    skills/
      <skill-name>/
        SKILL.md        # frontmatter (name, description) + инструкции
        ...             # дополнительные файлы навыка

В системный промпт попадают только имена и описания; полный текст модель
читает инструментом `read_skill`, когда навык действительно нужен.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from core.tools.base import Tool, ToolError
from core.tools.fs import Workspace, _read_text

logger = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
MAX_DESCRIPTION_CHARS = 1024

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    body: str


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Разбирает простой YAML-frontmatter: `ключ: значение`, в том числе многострочное.

    Полноценный YAML не поддерживается, чтобы не тянуть зависимость.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("no frontmatter")
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            break
    else:
        raise ValueError("frontmatter is not closed")

    values: dict[str, list[str]] = {}
    key = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0].isspace():
            if key:
                values[key].append(line.strip())
            continue
        name, separator, value = line.partition(":")
        if not separator:
            raise ValueError(f"bad frontmatter line: {line!r}")
        key = name.strip()
        value = value.strip()
        values[key] = [] if value in ("", ">", "|", ">-", "|-") else [value]

    meta = {}
    for name, parts in values.items():
        value = " ".join(parts)
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[name] = value
    return meta, "\n".join(lines[end + 1 :]).strip()


def load_skill(directory: Path) -> Skill:
    text = (directory / SKILL_FILE).read_text(encoding="utf-8-sig")
    meta, body = parse_frontmatter(text)
    name = meta.get("name") or directory.name
    if not _NAME_RE.match(name):
        raise ValueError(f"invalid skill name: {name!r}")
    description = meta.get("description", "").strip()
    if not description:
        raise ValueError("description is required")
    return Skill(name, description[:MAX_DESCRIPTION_CHARS], directory.resolve(), body)


class SkillLibrary:
    """Навыки из одной или нескольких папок. При совпадении имён побеждает первый."""

    def __init__(self, directories: Iterable[str | os.PathLike[str]] = ()) -> None:
        self._skills: dict[str, Skill] = {}
        for directory in directories:
            self.load(Path(directory).expanduser())

    def load(self, directory: Path) -> None:
        if not directory.is_dir():
            logger.warning("Skills directory not found: %s", directory)
            return
        for child in sorted(directory.iterdir()):
            if not (child / SKILL_FILE).is_file():
                continue
            try:
                skill = load_skill(child)
            except (OSError, ValueError) as exc:  # один плохой навык не мешает остальным
                logger.warning("Skipping skill %s: %s", child, exc)
                continue
            if skill.name in self._skills:
                logger.warning("Duplicate skill %s ignored: %s", skill.name, child)
                continue
            self._skills[skill.name] = skill

    def __len__(self) -> int:
        return len(self._skills)

    def all(self) -> list[Skill]:
        return list(self._skills.values())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def prompt_section(self) -> str:
        if not self._skills:
            return ""
        items = "\n".join(f"- {s.name}: {s.description}" for s in self._skills.values())
        return (
            "## Навыки\n\n"
            "Если задача подходит под описание навыка, сначала прочитай его инструментом "
            "`read_skill` и следуй инструкциям.\n\n"
            f"{items}"
        )


class ReadSkillTool(Tool):
    name = "read_skill"
    description = (
        "Load instructions of a skill listed in the system prompt. "
        "Pass `file` to read an additional file that the skill refers to."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Skill name"},
            "file": {"type": "string", "description": "Path relative to the skill folder"},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    def __init__(self, library: SkillLibrary) -> None:
        self.library = library

    def execute(self, name: str, file: str | None = None) -> str:
        skill = self.library.get(name)
        if skill is None:
            available = ", ".join(s.name for s in self.library.all()) or "none"
            raise ToolError(f"unknown skill '{name}'. Available: {available}")
        if file is None or file == SKILL_FILE:
            return skill.body or "[skill has no instructions]"
        return _read_text(Workspace(skill.directory).resolve(file), file)
