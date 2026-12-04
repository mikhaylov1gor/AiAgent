"""Загрузка системного промпта."""

from pathlib import Path

PROMPTS_DIR = Path(__file__).parent


def load_system_prompt() -> str:
    return (PROMPTS_DIR / "AGENTS.md").read_text(encoding="utf-8").strip()
