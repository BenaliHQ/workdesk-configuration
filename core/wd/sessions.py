"""SQLite storage for raw verbatim AI session logs (outside Obsidian Sync).

Stores raw verbatim sessions in `~/.local/state/workdesk/core/sessions.sqlite`,
stripping injected `<system-reminder>` harness dumps so only real human + agent
turns are kept. Indexed by `session_id`, `agent`, `model`, and `date`.
"""

import re
import sqlite3
from pathlib import Path

from wd import places

SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE)
DB_NAME = "sessions.sqlite"


def strip_harness_bloat(text):
    """Remove injected `<system-reminder>` blocks while preserving conversation verbatim."""
    cleaned = SYSTEM_REMINDER_RE.sub("", text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip() + "\n"


def db_path(state_dir=None):
    base = Path(state_dir) if state_dir else places.state_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / DB_NAME


def init_db(state_dir=None):
    path = db_path(state_dir)
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            date TEXT NOT NULL,
            agent TEXT NOT NULL,
            model TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def store_session(session_id, date, agent, model, title, raw_body, state_dir=None):
    """Upsert one cleaned verbatim session into SQLite. Returns cleaned character count."""
    cleaned = strip_harness_bloat(raw_body)
    conn = init_db(state_dir)
    try:
        conn.execute(
            """
            INSERT INTO sessions (session_id, date, agent, model, title, body)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                date=excluded.date,
                agent=excluded.agent,
                model=excluded.model,
                title=excluded.title,
                body=excluded.body
            """,
            (session_id, date, agent, model, title, cleaned),
        )
        conn.commit()
    finally:
        conn.close()
    return len(cleaned)


def get_session(session_id, state_dir=None):
    conn = init_db(state_dir)
    try:
        row = conn.execute(
            "SELECT session_id, date, agent, model, title, body FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "session_id": row[0],
        "date": row[1],
        "agent": row[2],
        "model": row[3],
        "title": row[4],
        "body": row[5],
    }
