"""SQLite-лог сообщений (FTS5-поиск) + audit-лог действий агента."""

import sqlite3
import threading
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
CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    session_id TEXT,
    tool       TEXT,
    peer       TEXT,
    status     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,
    target_key  TEXT NOT NULL,
    target_label TEXT,
    text        TEXT NOT NULL,
    tags        TEXT,
    session_id  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_target ON notes(target_type, target_key);
"""
# Внешний FTS5 по messages.text (+peer для фильтрации join-ом на messages).
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    content='messages',
    content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF text ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
    INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
"""


class MessageDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self.conn.executescript(SCHEMA)
        self._fts_ok = False
        try:
            self.conn.executescript(FTS_SCHEMA)
            self._fts_ok = True
            # Одноразовая заливка индекса для существующей БД.
            n_fts = self.conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0]
            n_msg = self.conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            if n_fts == 0 and n_msg > 0:
                self.conn.execute(
                    "INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')"
                )
        except sqlite3.Error:
            self._fts_ok = False  # нет FTS5 в этой сборке sqlite — fallback на LIKE
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.commit()

    # ---------- messages ----------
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
        with self._lock:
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

    def update_text(self, peer_id, msg_id, text):
        """MessageEdited: обновить текст (и FTS через триггер)."""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE messages SET text=? WHERE peer_id=? AND msg_id=?",
                (text, int(peer_id), int(msg_id)),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def delete_ids(self, peer_id, msg_ids):
        with self._lock:
            self.conn.executemany(
                "DELETE FROM messages WHERE peer_id=? AND msg_id=?",
                [(int(peer_id), int(m)) for m in msg_ids],
            )
            self.conn.commit()

    def recent(self, peer_id=None, limit=50):
        with self._lock:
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
        with self._lock:
            rows = None
            if self._fts_ok and query:
                # Фраза в кавычках = поиск подстроки через FTS5.
                phrase = '"' + query.replace('"', " ") + '"'
                try:
                    if peer_id is not None:
                        rows = self.conn.execute(
                            "SELECT m.* FROM messages_fts f JOIN messages m ON m.rowid=f.rowid "
                            "WHERE messages_fts MATCH ? AND m.peer_id=? "
                            "ORDER BY m.date_utc DESC LIMIT ?",
                            (phrase, int(peer_id), limit),
                        ).fetchall()
                    else:
                        rows = self.conn.execute(
                            "SELECT m.* FROM messages_fts f JOIN messages m ON m.rowid=f.rowid "
                            "WHERE messages_fts MATCH ? ORDER BY m.date_utc DESC LIMIT ?",
                            (phrase, limit),
                        ).fetchall()
                except sqlite3.Error:
                    rows = None
            if rows is None:  # fallback: LIKE (нет FTS5 или пустой запрос)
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

    def count(self):
        with self._lock:
            return self.conn.execute("SELECT count(*) FROM messages").fetchone()[0]

    # ---------- audit ----------
    def audit_insert(self, *, session_id=None, tool=None, peer=None, status=None):
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit(ts, session_id, tool, peer, status) VALUES (?,?,?,?,?)",
                (
                    ts,
                    session_id,
                    str(tool) if tool else None,
                    str(peer) if peer is not None else None,
                    status,
                ),
            )
            self.conn.commit()

    # ---------- заметки агента ----------
    def note_add(
        self,
        *,
        target_type,
        target_key,
        text,
        target_label=None,
        tags=None,
        session_id=None,
    ):
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO notes(target_type,target_key,target_label,text,tags,session_id,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    target_type,
                    target_key,
                    target_label,
                    text,
                    ",".join(tags) if isinstance(tags, (list, tuple)) else tags,
                    session_id,
                    now,
                    now,
                ),
            )
            self.conn.commit()
            return cur.lastrowid

    def notes_for(self, target_type, target_key, limit=50):
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM notes WHERE target_type=? AND target_key=? ORDER BY id DESC LIMIT ?",
                (target_type, target_key, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def notes_list(self, query=None, limit=50):
        with self._lock:
            if query:
                rows = self.conn.execute(
                    "SELECT * FROM notes WHERE text LIKE ? OR target_key LIKE ? OR target_label LIKE ? "
                    "ORDER BY id DESC LIMIT ?",
                    (f"%{query}%", f"%{query}%", f"%{query}%", limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM notes ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def note_delete(self, note_id=None, target_type=None, target_key=None):
        with self._lock:
            if note_id is not None:
                cur = self.conn.execute("DELETE FROM notes WHERE id=?", (int(note_id),))
            else:
                cur = self.conn.execute(
                    "DELETE FROM notes WHERE target_type=? AND target_key=?",
                    (target_type, target_key),
                )
            self.conn.commit()
            return cur.rowcount

    def audit_recent(self, limit=50):
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.conn.close()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
