"""Store the exact snapshot produced by core, including summaries and tool messages."""
import json


def load_history(conn, owner, session_id):
    row = conn.execute(
        "SELECT history FROM ui_sessions WHERE owner=? AND id=?", (owner, session_id)
    ).fetchone()
    return json.loads(row[0])


def save_history(conn, owner, session_id, history):
    conn.execute("UPDATE ui_sessions SET history=? WHERE owner=? AND id=?",
                 (json.dumps(history, ensure_ascii=False), owner, session_id))
