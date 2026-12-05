"""Persistent state shared by the personal assistant's local processes."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class Database:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS ui_sessions (
                    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, history TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS ui_active (
                    owner TEXT PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES ui_sessions(id)
                );
                CREATE TABLE IF NOT EXISTS ui_facts (
                    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, text TEXT NOT NULL,
                    vector TEXT NOT NULL, UNIQUE(owner, text)
                );
                CREATE TABLE IF NOT EXISTS ui_jobs (
                    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, channel TEXT NOT NULL,
                    request_id TEXT NOT NULL, input TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', reply TEXT,
                    UNIQUE(owner, channel, request_id)
                );
                CREATE INDEX IF NOT EXISTS ui_jobs_queue ON ui_jobs(owner, status, id);
            """)

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn
        finally:
            conn.close()
