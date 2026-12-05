import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOTENV = ROOT / ".env"


def database_path():
    return Path(os.getenv("ASSISTANT_DB") or ROOT / "docker-data" / "assistant.sqlite3")


def owner_id():
    return os.environ.get("ASSISTANT_OWNER_ID", "").strip() or "local"


def dotenv_values(path=None):
    """Values of the .env in the repository root, in the format Docker Compose reads it."""
    values = {}
    try:
        lines = Path(path or DOTENV).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name.removeprefix("export ").strip()] = value
    return values


def setting(name, default=None):
    """A setting: the environment variable first, then the .env in the repository root."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        value = dotenv_values().get(name)
    return default if value is None or not value.strip() else value.strip()
