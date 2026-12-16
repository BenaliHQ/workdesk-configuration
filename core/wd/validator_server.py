"""HTTP server and CLI controller for Context Validator.

Serves the mobile-first PWA (`validator_ui.html`) and JSON API over stdlib
`ThreadingHTTPServer` backed by `ValidatorDB` (SQLite WAL).

Endpoints:
  GET  /                       -> Context Validator PWA HTML
  GET  /manifest.json          -> PWA Web App Manifest
  GET  /api/health             -> {ok, mode, stats}
  GET  /api/cards              -> {mode, stats, cards: [...pending]}
  GET  /api/recent             -> {mode, stats, recent: [...decided/applied/dry_run_done]}
  POST /api/cards/<id>/decide  -> conditional decide (200 ok | 409 conflict)
  POST /api/cards/<id>/undo    -> server-side undo within undo_until (200 ok | 409 expired)
  POST /api/cards/<id>/retry   -> move failed card back to pending
  POST /api/dry-run/reset      -> reset dry-run decisions back to pending (dry-run mode only)
  POST /api/scan               -> trigger fresh vault scan into SQLite

Python 3.9+ stdlib only.
"""

import json
import os
import re
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

from wd import validator_db, validator_exec, validator_scan

UI_PATH = Path(__file__).resolve().parent / "validator_ui.html"

MANIFEST = {
    "name": "Context Validator",
    "short_name": "Validator",
    "description": "Single-card context review and voice enrichment for Workdesk.",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0F1115",
    "theme_color": "#0F1115",
    "icons": [
        {
            "src": "/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<rect width="128" height="128" rx="28" fill="#111318"/>'
    '<rect x="24" y="28" width="80" height="72" rx="14" fill="#1C2029" stroke="#3B82F6" stroke-width="5"/>'
    '<path d="M46 65l12 12 26-28" fill="none" stroke="#34D399" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ValidatorApp:
    """Shared state for HTTP handlers and background undo-window finalizer."""

    def __init__(self, vault_root, db=None, dry_run=True, sample_limit=None):
        self.vault_root = Path(vault_root).resolve()
        self.db = db or validator_db.ValidatorDB()
        self.dry_run = bool(dry_run)
        self.sample_limit = sample_limit
        self._stop = threading.Event()
        self._worker = None

    def start_background_worker(self):
        if self._worker is not None:
            return
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    def stop_background_worker(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(2.0):
            try:
                if self.dry_run:
                    self.db.finalize_due_decisions(dry_run=True)
                else:
                    validator_exec.process_due_live(self.vault_root, self.db)
            except Exception:
                pass


def make_handler(app):
    """Build a BaseHTTPRequestHandler bound to `app`."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Keep logs clean; only emit if WD_VALIDATOR_VERBOSE=1
            if os.environ.get("WD_VALIDATOR_VERBOSE") == "1":
                super().log_message(fmt, *args)

        def _send_bytes(self, code, content_type, data):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, code, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, "application/json; charset=utf-8", raw)

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 262144:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                html = UI_PATH.read_bytes()
                return self._send_bytes(200, "text/html; charset=utf-8", html)
            if path == "/manifest.json":
                return self._send_json(200, MANIFEST)
            if path == "/icon.svg":
                return self._send_bytes(200, "image/svg+xml", ICON_SVG.encode("utf-8"))
            if path == "/api/health":
                app.db.finalize_due_decisions(dry_run=app.dry_run)
                return self._send_json(200, {
                    "ok": True,
                    "mode": "dry_run" if app.dry_run else "live",
                    "vault": str(app.vault_root),
                    "stats": app.db.stats(),
                })
            if path == "/api/cards":
                app.db.finalize_due_decisions(dry_run=app.dry_run)
                return self._send_json(200, {
                    "mode": "dry_run" if app.dry_run else "live",
                    "stats": app.db.stats(),
                    "cards": app.db.list_pending(limit=100),
                })
            if path == "/api/recent":
                app.db.finalize_due_decisions(dry_run=app.dry_run)
                return self._send_json(200, {
                    "mode": "dry_run" if app.dry_run else "live",
                    "stats": app.db.stats(),
                    "recent": app.db.list_recent(limit=40),
                })
            return self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})

            m_decide = re.match(r"^/api/cards/([^/]+)/decide$", path)
            if m_decide:
                card_id = m_decide.group(1)
                card = app.db.get_card(card_id)
                if card is None:
                    return self._send_json(404, {"error": "card_not_found"})
                action = (body.get("action") or "").strip()
                text = (body.get("text") or "").strip()
                meta = body.get("meta")
                if not action:
                    action = "enrich" if text else "approve"
                preview = validator_scan.build_preview_diff(card, action, text)
                status, updated = app.db.decide(
                    card_id,
                    action=action,
                    text=text,
                    meta=meta,
                    dry_run=app.dry_run,
                    preview=preview,
                    undo_seconds=6,
                )
                if status == "conflict":
                    return self._send_json(409, {
                        "error": "already_decided",
                        "card": updated,
                        "stats": app.db.stats(),
                    })
                return self._send_json(200, {
                    "ok": True,
                    "mode": "dry_run" if app.dry_run else "live",
                    "card": updated,
                    "preview": preview,
                    "stats": app.db.stats(),
                })

            m_undo = re.match(r"^/api/cards/([^/]+)/(?:undo|restore)$", path)
            if m_undo:
                card_id = m_undo.group(1)
                status, updated = app.db.undo(card_id)
                if status == "not_found":
                    return self._send_json(404, {"error": "card_not_found"})
                if status == "expired":
                    return self._send_json(409, {"error": "undo_expired", "card": updated})
                return self._send_json(200, {
                    "ok": True,
                    "card": updated,
                    "stats": app.db.stats(),
                })

            m_retry = re.match(r"^/api/cards/([^/]+)/retry$", path)
            if m_retry:
                ok = app.db.retry_failed(m_retry.group(1))
                return self._send_json(200 if ok else 409, {"ok": ok, "stats": app.db.stats()})

            if path == "/api/dry-run/reset":
                if not app.dry_run:
                    return self._send_json(403, {"error": "only_available_in_dry_run"})
                count = app.db.reset_dry_run()
                return self._send_json(200, {"ok": True, "reset": count, "stats": app.db.stats()})

            if path == "/api/scan":
                counts = validator_scan.scan_vault_to_db(
                    app.vault_root, app.db, limit_sample=app.sample_limit
                )
                return self._send_json(200, {"ok": True, "scan": counts, "stats": app.db.stats()})

            return self._send_json(404, {"error": "not_found"})

    return Handler


def create_server(vault_root, host="127.0.0.1", port=8765, db=None, dry_run=True, sample_limit=None):
    app = ValidatorApp(vault_root, db=db, dry_run=dry_run, sample_limit=sample_limit)
    app.start_background_worker()
    server = ThreadingHTTPServer((host, int(port)), make_handler(app))
    server.validator_app = app
    return server


def serve(vault_root, host="127.0.0.1", port=8765, db=None, dry_run=True, sample_limit=None, out=None):
    server = create_server(
        vault_root, host=host, port=port, db=db, dry_run=dry_run, sample_limit=sample_limit
    )
    mode = "DRY-RUN" if dry_run else "LIVE"
    if out is not None:
        print(
            "Context Validator (%s) listening on http://%s:%d (vault: %s)"
            % (mode, host, server.server_address[1], Path(vault_root).resolve()),
            file=out,
            flush=True,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.validator_app.stop_background_worker()
        server.server_close()
    return 0
