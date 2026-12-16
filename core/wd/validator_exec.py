"""Deterministic live executor for Context Validator.

Processes decided cards whose `undo_until` window has elapsed:
- Cards with free-text dictation (`decision_text`) -> `awaiting_agent`
- Deterministic 1-tap actions (`approve`, `keep_both`, `merge`, `delete`, `accept_guesses`)
  -> verify `source_sha256` (auto-refresh if note changed!), execute safely via `wd`,
     record `applied` + summary, or `failed` on unexpected error.

Never writes under `writing/`. Python 3.9+ stdlib only.
"""

import datetime
import json
import shutil
import time
from pathlib import Path

from wd import merge, places, validator_db, validator_scan, watch


def _mark_reviewed_in_watch(rel_paths, state_dir=None):
    wstate = watch._load_watch_state(state_dir)
    reviewed = set(wstate.get("reviewed_paths", []))
    for p in rel_paths:
        if p:
            reviewed.add(p)
    wstate["reviewed_paths"] = sorted(reviewed)
    watch._save_watch_state(wstate, state_dir)


def _apply_one(vault_root, db, card, state_dir=None):
    """Apply one deterministic decided card to `vault_root`. Returns (status, message)."""
    vault_root = Path(vault_root).resolve()
    action = card.get("decision_action") or ""
    kind = card.get("kind") or ""
    payload = card.get("payload") or {}
    source_path = card.get("source_path")

    # Never touch writing/
    if source_path and places.in_home(source_path, places.WRITING):
        return "failed", "Refused: cannot modify files under writing/."

    # Staleness guard (auto-refresh instead of stranding in failed)
    if source_path and card.get("source_sha256"):
        full = vault_root / source_path
        if full.is_file():
            current_sha = validator_scan.sha256_file(full)
            if current_sha and current_sha != card["source_sha256"]:
                if kind in ("company", "person", "speaker"):
                    fresh = validator_scan.build_card_for_note(vault_root, source_path, kind)
                    db.refresh_stale_card(card["id"], fresh["payload"], fresh["source_sha256"])
                    return "refreshed", "Underlying note changed; refreshed card back to pending."

    if action == "approve":
        if source_path:
            _mark_reviewed_in_watch([source_path], state_dir)
        return "applied", "Verified %s." % (source_path or card.get("title"))

    if action == "keep_both":
        paths = [
            payload.get("primary_note", {}).get("path"),
            payload.get("duplicate_note", {}).get("path"),
        ]
        _mark_reviewed_in_watch(paths, state_dir)
        return "applied", "Kept both notes separate."

    if action == "merge" and kind == "duplicate":
        keep_rel = payload.get("primary_note", {}).get("path", "")
        dup_rel = payload.get("duplicate_note", {}).get("path", "")
        if not keep_rel or not dup_rel:
            return "failed", "Missing primary or duplicate path."
        keep_path = vault_root / keep_rel
        dup_path = vault_root / dup_rel
        if not keep_path.is_file() or not dup_path.is_file():
            return "applied", "One of the notes was already merged or removed."
        res = merge.merge_objects(vault_root, keep_rel, dup_rel, apply=True)
        _mark_reviewed_in_watch([keep_rel, dup_rel], state_dir)
        return "applied", "Merged %s into %s (%d links updated)." % (
            dup_rel, keep_rel, res.get("rewritten_files", 0)
        )

    if action == "delete" and source_path:
        target = vault_root / source_path
        if target.is_file():
            snap_dir = Path("/tmp") / ("validator-deleted-%d" % int(time.time()))
            snap_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(target), str(snap_dir / target.name))
            target.unlink()
            _mark_reviewed_in_watch([source_path], state_dir)
            return "applied", "Removed %s (backup saved in %s)." % (source_path, snap_dir)
        return "applied", "%s was already removed." % source_path

    if action == "accept_guesses" and kind == "speaker" and source_path:
        target = vault_root / source_path
        if target.is_file():
            text = target.read_text(encoding="utf-8")
            updated = text.replace("speaker-check: needs-review", "speaker-check: verified")
            if updated != text:
                target.write_text(updated, encoding="utf-8")
        return "applied", "Marked %s speaker-check: verified." % source_path

    return "awaiting_agent", "Queued for agent execution (%s)." % action


def process_due_live(vault_root, db, state_dir=None, now=None):
    """Run one pass of live execution for due decided cards."""
    db.finalize_due_decisions(dry_run=False, now=now)
    now_iso = validator_db._iso(now or validator_db._utcnow())
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT * FROM cards WHERE status='decided' AND (undo_until IS NULL OR undo_until <= ?)",
            (now_iso,),
        ).fetchall()
        due = [db._row_to_dict(r) for r in rows]
    finally:
        conn.close()

    results = []
    for card in due:
        cid = card["id"]
        conn = db._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cards SET status='applying' WHERE id=? AND status='decided'", (cid,)
            )
            conn.execute("COMMIT")
            if cur.rowcount == 0:
                continue
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        try:
            status, msg = _apply_one(vault_root, db, card, state_dir=state_dir)
        except Exception as exc:
            status, msg = "failed", str(exc)

        if status == "refreshed":
            results.append((cid, status, msg))
            continue

        done_iso = validator_db._iso(validator_db._utcnow())
        conn = db._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if status == "applied":
                conn.execute(
                    "UPDATE cards SET status='applied', apply_result=?, applied_at=? WHERE id=?",
                    (msg, done_iso, cid),
                )
            else:
                conn.execute(
                    "UPDATE cards SET status=?, apply_result=? WHERE id=?",
                    (status, msg, cid),
                )
            db._log_event(conn, cid, status, {"message": msg}, done_iso)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        results.append((cid, status, msg))
    return results
