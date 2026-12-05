import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def database_path():
    return Path(os.getenv("ASSISTANT_DB") or ROOT / "docker-data" / "assistant.sqlite3")


def owner_id():
    return os.environ.get("ASSISTANT_OWNER_ID", "").strip() or "local"
