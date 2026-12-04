"""Сборка системного промпта."""

from __future__ import annotations

from pathlib import Path

from core.skills import SkillLibrary

PROMPTS_DIR = Path(__file__).parent
SKILLS_DIR = PROMPTS_DIR / "skills"


def load_system_prompt(skills: SkillLibrary | None = None) -> str:
    """AGENTS.md плюс список доступных навыков."""
    prompt = (PROMPTS_DIR / "AGENTS.md").read_text(encoding="utf-8").strip()
    section = skills.prompt_section() if skills else ""
    return f"{prompt}\n\n{section}" if section else prompt
