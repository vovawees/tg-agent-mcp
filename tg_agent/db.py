"""SQLite-лог входящих/исходящих сообщений."""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    peer_id    INTEGER NOT NULL,
    msg_id     INTEGER NOT NULL,
    peer_name  TEXT,
    sender_id  INTEGER,
    sender_name TEXT,
    text       TEXT,
    media_type TEXT,
    date_utc   TEXT,
    out        INTEGER DEFAULT 0,
    PRIMARY KEY (peer_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date_utc);
CREATE INDEX IF NOT EXISTS idx_messages_text ON messages(text);
"""


class MessageDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("PRAGMA journal_mode=WAL")

    def insert(
        self,
        *,
        peer_id,
        msg_id,
        peer_name=None,
        sender_id=None,
        sender_name=None,
        text=None,
        media_type=None,
        date=None,
        out=False,
    ):
        dt = date or datetime.now(timezone.utc)
        if isinstance(dt, datetime):
            dt = dt.astimezone(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
            (
                int(peer_id),
                int(msg_id),
                peer_name,
                _int(sender_id),
                sender_name,
                text,
                media_type,
                str(dt),
                1 if out else 0,
            ),
        )
        self.conn.commit()

    def recent(self, peer_id=None, limit=50):
        if peer_id is None:
            rows = self.conn.execute(
                "SELECT * FROM messages ORDER BY date_utc DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE peer_id=? ORDER BY date_utc DESC LIMIT ?",
                (int(peer_id), limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def search(self, query, peer_id=None, limit=50):
        q = f"%{query}%"
        if peer_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE text LIKE ? AND peer_id=? ORDER BY date_utc DESC LIMIT ?",
                (q, int(peer_id), limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE text LIKE ? ORDER BY date_utc DESC LIMIT ?",
                (q, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.conn.close()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
