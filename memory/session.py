"""Session commands run in the same FIFO as ordinary messages."""


def new_session(conn, owner):
    cursor = conn.execute("INSERT INTO ui_sessions(owner) VALUES (?)", (owner,))
    session_id = cursor.lastrowid
    conn.execute(
        "INSERT INTO ui_active VALUES (?, ?) ON CONFLICT(owner) DO UPDATE SET session_id=excluded.session_id",
        (owner, session_id),
    )
    return session_id


def active_session(conn, owner):
    row = conn.execute("SELECT session_id FROM ui_active WHERE owner=?", (owner,)).fetchone()
    return row[0] if row else new_session(conn, owner)


def list_sessions(conn, owner):
    return [row[0] for row in conn.execute(
        "SELECT id FROM ui_sessions WHERE owner=? ORDER BY id DESC", (owner,)
    )]


def select_session(conn, owner, session_id):
    row = conn.execute("SELECT id FROM ui_sessions WHERE owner=? AND id=?", (owner, session_id)).fetchone()
    if row is None:
        raise ValueError("Такой сессии у вас нет.")
    conn.execute("UPDATE ui_active SET session_id=? WHERE owner=?", (session_id, owner))
