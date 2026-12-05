"""Durable FIFO and a crash-released worker lock per owner."""
import hashlib
import sqlite3
from contextlib import contextmanager


def enqueue(db, owner, channel, request_id, text):
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO ui_jobs(owner,channel,request_id,input) VALUES (?,?,?,?) "
            "ON CONFLICT(owner,channel,request_id) DO NOTHING", (owner, channel, request_id, text)
        )
        return conn.execute(
            "SELECT id FROM ui_jobs WHERE owner=? AND channel=? AND request_id=?",
            (owner, channel, request_id)
        ).fetchone()[0]


@contextmanager
def worker_lock(db, owner):
    # A separate SQLite file lets other processes enqueue while the LLM is running.
    digest = hashlib.sha256(owner.encode()).hexdigest()
    lock = sqlite3.connect(db.path.with_name(f"{db.path.stem}.worker-{digest}.sqlite3"), timeout=0)
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            yield False
        else:
            yield True
    finally:
        lock.close()


def claim(db, owner):
    # Only called by the lock holder. A leftover running job lost its worker.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ui_jobs SET status='failed', reply=? WHERE owner=? AND status='running'",
            ("Обработка прервалась. Проверьте результат инструментов перед повтором.", owner),
        )
        job = conn.execute(
            "SELECT * FROM ui_jobs WHERE owner=? AND status='pending' ORDER BY id LIMIT 1", (owner,)
        ).fetchone()
        if job:
            conn.execute("UPDATE ui_jobs SET status='running' WHERE id=?", (job["id"],))
        return job


def finish(conn, job_id, reply, status="done"):
    conn.execute("UPDATE ui_jobs SET status=?, reply=? WHERE id=?", (status, reply, job_id))


def result(db, owner, job_id):
    with db.transaction() as conn:
        row = conn.execute("SELECT reply FROM ui_jobs WHERE owner=? AND id=?", (owner, job_id)).fetchone()
        return row[0]
