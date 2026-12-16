"""SQLite WAL state machine and store for Context Validator.

Explicit card lifecycle (never inferred from missing fields):
  pending -> decided (with server-side 6s undo_until)
          -> dry_run_done (in --dry-run mode; replayable or resettable)
          -> awaiting_agent (when Wispr Flow dictation needs agent enrichment)
          -> applying -> applied | failed
  pending -> snoozed (re-enters pending when snooze_until passes)
  pending -> obsolete (reconciled automatically when underlying issue is gone)

Python 3.9+ stdlib only.
"""

import datetime
import json
import sqlite3
import uuid
from pathlib import Path

from wd import places

DB_FILENAME = "validator.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id              TEXT PRIMARY KEY,
  dedupe_key      TEXT NOT NULL UNIQUE,
  kind            TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pending',
  priority        INTEGER NOT NULL DEFAULT 50,
  title           TEXT NOT NULL,
  ask             TEXT NOT NULL,
  source_path     TEXT,
  source_sha256   TEXT,
  payload_json    TEXT NOT NULL,
  decision_action TEXT,
  decision_text   TEXT,
  decision_meta   TEXT,
  apply_result    TEXT,
  undo_until      TEXT,
  snooze_until    TEXT,
  created_at      TEXT NOT NULL,
  decided_at      TEXT,
  applied_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_cards_status_prio
  ON cards(status, priority, created_at);

CREATE TABLE IF NOT EXISTS events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id     TEXT NOT NULL,
  event_type  TEXT NOT NULL,
  detail_json TEXT,
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_card
  ON events(card_id, id);
"""


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.replace(microsecond=0).isoformat()


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def default_db_path(state_dir=None):
    base = Path(state_dir) if state_dir else places.state_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / DB_FILENAME


class ValidatorDB:
    """Thread-safe, multi-process-safe SQLite WAL store for validator cards."""

    def __init__(self, db_path=None):
        self.path = Path(db_path) if db_path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self):
        conn = sqlite3.connect(
            str(self.path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self):
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _row_to_dict(self, row):
        if row is None:
            return None
        d = dict(row)
        try:
            d["payload"] = json.loads(d.pop("payload_json"))
        except (ValueError, KeyError):
            d["payload"] = {}
        raw_meta = d.get("decision_meta")
        if raw_meta:
            try:
                d["decision_meta"] = json.loads(raw_meta)
            except ValueError:
                pass
        return d

    def _log_event(self, conn, card_id, event_type, detail=None, now_iso=None):
        conn.execute(
            "INSERT INTO events (card_id, event_type, detail_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                card_id,
                event_type,
                json.dumps(detail) if detail is not None else None,
                now_iso or _iso(_utcnow()),
            ),
        )

    def upsert_card(
        self,
        dedupe_key,
        kind,
        title,
        ask,
        payload,
        source_path=None,
        source_sha256=None,
        priority=50,
        reopen_if_applied=False,
    ):
        """Insert a new card or refresh an existing pending card idempotently.

        Returns (action, card_id) where action is 'created' | 'refreshed' | 'reopened' | 'unchanged'.
        """
        now_iso = _iso(_utcnow())
        payload_str = json.dumps(payload, ensure_ascii=False)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id, status FROM cards WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if row is None:
                card_id = str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO cards (id, dedupe_key, kind, status, priority, title, ask, "
                    "source_path, source_sha256, payload_json, created_at) "
                    "VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        card_id, dedupe_key, kind, int(priority), title, ask,
                        source_path, source_sha256, payload_str, now_iso,
                    ),
                )
                self._log_event(conn, card_id, "created", {"dedupe_key": dedupe_key, "kind": kind}, now_iso)
                conn.execute("COMMIT")
                return "created", card_id

            card_id, status = row["id"], row["status"]
            if status == "pending":
                conn.execute(
                    "UPDATE cards SET priority=?, title=?, ask=?, source_path=?, "
                    "source_sha256=?, payload_json=? WHERE id=?",
                    (int(priority), title, ask, source_path, source_sha256, payload_str, card_id),
                )
                conn.execute("COMMIT")
                return "refreshed", card_id

            if reopen_if_applied and status in ("applied", "obsolete"):
                conn.execute(
                    "UPDATE cards SET status='pending', priority=?, title=?, ask=?, "
                    "source_path=?, source_sha256=?, payload_json=?, "
                    "decision_action=NULL, decision_text=NULL, decision_meta=NULL, "
                    "apply_result=NULL, undo_until=NULL, decided_at=NULL, applied_at=NULL "
                    "WHERE id=?",
                    (int(priority), title, ask, source_path, source_sha256, payload_str, card_id),
                )
                self._log_event(conn, card_id, "requeued", {"prev_status": status}, now_iso)
                conn.execute("COMMIT")
                return "reopened", card_id

            conn.execute("COMMIT")
            return "unchanged", card_id
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reconcile_obsolete(self, active_dedupe_keys, kinds=None):
        """Mark pending cards whose underlying condition disappeared as obsolete."""
        now_iso = _iso(_utcnow())
        active = set(active_dedupe_keys)
        conn = self._connect()
        closed = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                rows = conn.execute(
                    "SELECT id, dedupe_key FROM cards WHERE status='pending' AND kind IN (%s)" % placeholders,
                    tuple(kinds),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, dedupe_key FROM cards WHERE status='pending'"
                ).fetchall()
            for r in rows:
                if r["dedupe_key"] not in active:
                    conn.execute("UPDATE cards SET status='obsolete' WHERE id=?", (r["id"],))
                    self._log_event(conn, r["id"], "obsolete", {"dedupe_key": r["dedupe_key"]}, now_iso)
                    closed.append(r["id"])
            conn.execute("COMMIT")
            return closed
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def wake_snoozed(self, now=None):
        """Re-activate snoozed cards whose snooze_until has elapsed."""
        now_iso = _iso(now or _utcnow())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id FROM cards WHERE status='snoozed' AND snooze_until IS NOT NULL AND snooze_until <= ?",
                (now_iso,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE cards SET status='pending', snooze_until=NULL WHERE id=?",
                    (r["id"],),
                )
                self._log_event(conn, r["id"], "requeued", {"reason": "snooze_expired"}, now_iso)
            conn.execute("COMMIT")
            return len(rows)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_card(self, card_id):
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            return self._row_to_dict(row)
        finally:
            conn.close()

    def list_pending(self, limit=50):
        self.wake_snoozed()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM cards WHERE status='pending' "
                "ORDER BY priority ASC, created_at ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def list_recent(self, limit=30):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM cards WHERE status != 'pending' "
                "ORDER BY COALESCE(decided_at, created_at) DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def stats(self):
        self.wake_snoozed()
        conn = self._connect()
        try:
            counts = {
                "pending": 0,
                "decided": 0,
                "awaiting_agent": 0,
                "applying": 0,
                "applied": 0,
                "failed": 0,
                "snoozed": 0,
                "dry_run_done": 0,
                "obsolete": 0,
            }
            for r in conn.execute("SELECT status, COUNT(*) AS c FROM cards GROUP BY status"):
                counts[r["status"]] = r["c"]
            oldest = conn.execute(
                "SELECT MIN(decided_at) AS oldest FROM cards WHERE status='awaiting_agent'"
            ).fetchone()
            counts["oldest_awaiting_agent_at"] = oldest["oldest"] if oldest else None
            return counts
        finally:
            conn.close()

    def decide(
        self,
        card_id,
        action,
        text="",
        meta=None,
        dry_run=False,
        preview="",
        undo_seconds=6,
        now=None,
    ):
        """Conditionally decide a pending card.

        Returns ('ok', card_dict) or ('conflict', current_card_dict) if not pending.
        """
        now_dt = now or _utcnow()
        now_iso = _iso(now_dt)
        undo_until = _iso(now_dt + datetime.timedelta(seconds=int(undo_seconds)))
        clean_text = (text or "").strip()
        meta_str = json.dumps(meta, ensure_ascii=False) if meta is not None else None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if action == "skip" and not clean_text:
                # Keep card in pending queue, cycled cleanly to the back (Slack Catch Up 'Keep unread')
                row = conn.execute(
                    "SELECT * FROM cards WHERE id=? AND status='pending'", (card_id,)
                ).fetchone()
                if row is None:
                    existing = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                    conn.execute("COMMIT")
                    return "conflict", self._row_to_dict(existing)
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(priority), 50) AS m FROM cards WHERE status='pending'"
                ).fetchone()
                new_prio = int(max_row["m"]) + 10
                payload = json.loads(row["payload_json"])
                payload["skipped"] = True
                prev_meta = json.dumps({"prev_priority": int(row["priority"])})
                conn.execute(
                    "UPDATE cards SET priority=?, payload_json=?, decision_action='skip', "
                    "decision_meta=?, undo_until=?, decided_at=? WHERE id=?",
                    (new_prio, json.dumps(payload, ensure_ascii=False), prev_meta, undo_until, now_iso, card_id),
                )
                self._log_event(conn, card_id, "skipped", {"new_priority": new_prio}, now_iso)
                updated = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                conn.execute("COMMIT")
                return "ok", self._row_to_dict(updated)

            target_status = "decided"
            snooze_until = None
            cur = conn.execute(
                "UPDATE cards SET status=?, decision_action=?, decision_text=?, "
                "decision_meta=?, apply_result=?, undo_until=?, snooze_until=?, decided_at=? "
                "WHERE id=? AND status='pending'",
                (
                    target_status, action, clean_text, meta_str,
                    preview or None, undo_until, snooze_until, now_iso, card_id,
                ),
            )
            if cur.rowcount == 0:
                existing = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                conn.execute("COMMIT")
                return "conflict", self._row_to_dict(existing)

            self._log_event(
                conn, card_id, "decided",
                {"action": action, "has_text": bool(clean_text), "dry_run": bool(dry_run)},
                now_iso,
            )
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            conn.execute("COMMIT")
            return "ok", self._row_to_dict(row)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def undo(self, card_id, now=None):
        """Reverse a recent decision if still inside undo_until (or snoozed / dry_run_done).

        Returns ('ok', card_dict) or ('expired', card_dict).
        """
        now_dt = now or _utcnow()
        now_iso = _iso(now_dt)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return "not_found", None
            status = row["status"]
            undo_dt = _parse_iso(row["undo_until"])
            is_deferred_skip = (status == "pending" and row["decision_action"] == "skip")
            can_undo = False
            if status in ("dry_run_done", "snoozed") or is_deferred_skip:
                can_undo = True
            elif status == "decided" and (undo_dt is None or now_dt <= undo_dt):
                can_undo = True

            if not can_undo:
                conn.execute("COMMIT")
                return "expired", self._row_to_dict(row)

            restore_prio = int(row["priority"])
            if is_deferred_skip and row["decision_meta"]:
                try:
                    restore_prio = int(json.loads(row["decision_meta"]).get("prev_priority", restore_prio))
                except (ValueError, TypeError):
                    pass
            payload = json.loads(row["payload_json"])
            payload.pop("skipped", None)

            conn.execute(
                "UPDATE cards SET status='pending', priority=?, payload_json=?, decision_action=NULL, "
                "decision_text=NULL, decision_meta=NULL, apply_result=NULL, undo_until=NULL, "
                "snooze_until=NULL, decided_at=NULL WHERE id=?",
                (restore_prio, json.dumps(payload, ensure_ascii=False), card_id),
            )
            self._log_event(conn, card_id, "undone", {"prev_status": status}, now_iso)
            updated = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            conn.execute("COMMIT")
            return "ok", self._row_to_dict(updated)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def finalize_due_decisions(self, dry_run=True, now=None):
        """Advance decided cards whose undo_until has elapsed.

        In dry_run mode: decided -> dry_run_done.
        In live mode: dictated cards -> awaiting_agent; deterministic cards stay ready for executor.
        """
        now_iso = _iso(now or _utcnow())
        conn = self._connect()
        moved = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, decision_action, decision_text FROM cards "
                "WHERE status='decided' AND (undo_until IS NULL OR undo_until <= ?)",
                (now_iso,),
            ).fetchall()
            for r in rows:
                if dry_run:
                    conn.execute(
                        "UPDATE cards SET status='dry_run_done' WHERE id=?",
                        (r["id"],),
                    )
                    self._log_event(conn, r["id"], "dry_run_done", None, now_iso)
                    moved.append((r["id"], "dry_run_done"))
                elif (r["decision_text"] or "").strip() or r["decision_action"] == "enrich":
                    conn.execute(
                        "UPDATE cards SET status='awaiting_agent' WHERE id=?",
                        (r["id"],),
                    )
                    self._log_event(conn, r["id"], "awaiting_agent", None, now_iso)
                    moved.append((r["id"], "awaiting_agent"))
            conn.execute("COMMIT")
            return moved
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def refresh_stale_card(self, card_id, new_payload, new_sha256):
        """Auto-refresh a card whose underlying note changed instead of stranding in failed."""
        now_iso = _iso(_utcnow())
        payload = dict(new_payload)
        payload["note_updated"] = True
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE cards SET status='pending', payload_json=?, source_sha256=?, "
                "decision_action=NULL, decision_text=NULL, decision_meta=NULL, "
                "apply_result=NULL, undo_until=NULL, decided_at=NULL WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), new_sha256, card_id),
            )
            self._log_event(conn, card_id, "requeued", {"reason": "note_updated"}, now_iso)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def retry_failed(self, card_id):
        now_iso = _iso(_utcnow())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cards SET status='pending', apply_result=NULL, decided_at=NULL, undo_until=NULL "
                "WHERE id=? AND status='failed'",
                (card_id,),
            )
            if cur.rowcount:
                self._log_event(conn, card_id, "requeued", {"reason": "manual_retry"}, now_iso)
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reset_dry_run(self):
        """Return all dry_run_done (and decided/snoozed) test cards back to pending."""
        now_iso = _iso(_utcnow())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cards SET status='pending', decision_action=NULL, decision_text=NULL, "
                "decision_meta=NULL, apply_result=NULL, undo_until=NULL, snooze_until=NULL, "
                "decided_at=NULL WHERE status IN ('dry_run_done', 'decided', 'snoozed')"
            )
            conn.execute("COMMIT")
            return cur.rowcount
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def replay_dry_run(self):
        """Promote dry_run_done cards to live decided/awaiting_agent for execution."""
        now_iso = _iso(_utcnow())
        conn = self._connect()
        count = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, decision_action, decision_text FROM cards WHERE status='dry_run_done'"
            ).fetchall()
            for r in rows:
                nxt = "awaiting_agent" if ((r["decision_text"] or "").strip() or r["decision_action"] == "enrich") else "decided"
                conn.execute(
                    "UPDATE cards SET status=?, undo_until=? WHERE id=?",
                    (nxt, now_iso, r["id"]),
                )
                self._log_event(conn, r["id"], "replayed", {"to": nxt}, now_iso)
                count += 1
            conn.execute("COMMIT")
            return count
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
