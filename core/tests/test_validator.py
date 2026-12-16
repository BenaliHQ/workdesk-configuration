"""Unit, state-machine, concurrency, and HTTP API tests for Context Validator."""

import datetime
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from wd import validator_db, validator_scan, validator_server  # noqa: E402


def _make_sample_vault(root):
    root = Path(root)
    (root / "objects" / "companies").mkdir(parents=True)
    (root / "objects" / "people").mkdir(parents=True)
    (root / "objects" / "meetings").mkdir(parents=True)
    (root / "sources" / "recordings").mkdir(parents=True)

    (root / "objects" / "companies" / "byrd-building.md").write_text(
        "---\nname: Byrd Building\nrelationship: client\nwebsite: https://byrdbuilding.com\n---\n\n"
        "# Byrd Building\n\nCustom home builder in Oklahoma City.\n",
        encoding="utf-8",
    )
    (root / "objects" / "companies" / "bird.md").write_text(
        "---\nname: Bird\nrelationship: client\n---\n\n# Bird\n\nMentioned on call.\n",
        encoding="utf-8",
    )
    (root / "objects" / "people" / "dava-byrd.md").write_text(
        "---\nname: Dava Byrd\n---\n\n# Dava Byrd\n\nSpoke about selections.\n",
        encoding="utf-8",
    )
    (root / "sources" / "recordings" / "2026-11-30-team.md").write_text(
        "---\ntitle: Team Sync\ndate: 2026-11-30\n---\n\n"
        "04:12 Speaker A: I will send over the updated QuickBooks export before Friday for Dava Byrd.\n"
        "05:00 Speaker B: Sounds great, thanks for handling the Bird selections update.\n",
        encoding="utf-8",
    )
    (root / "objects" / "meetings" / "2026-11-30-team-sync.md").write_text(
        "---\nname: Team Sync\ndate: 2026-11-30\nspeaker-check: needs-review\n"
        "attendees: Luciano Angelini, Jimena Nunez\n"
        "source: '[[sources/recordings/2026-11-30-team|Team Sync]]'\n---\n\n"
        "# Team Sync\n\nWeekly sync covering QBO exports.\n",
        encoding="utf-8",
    )
    return root


class TestValidatorStateMachine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = validator_db.ValidatorDB(Path(self.tmp.name) / "validator.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_idempotent_upsert_and_reconcile_obsolete(self):
        a1, cid = self.db.upsert_card("k1", "company", "Bird", "Keep Bird?", {"x": 1})
        self.assertEqual(a1, "created")
        a2, cid2 = self.db.upsert_card("k1", "company", "Bird", "Keep Bird?", {"x": 2})
        self.assertEqual(a2, "refreshed")
        self.assertEqual(cid, cid2)
        self.assertEqual(self.db.get_card(cid)["payload"]["x"], 2)

        closed = self.db.reconcile_obsolete(set())
        self.assertEqual(closed, [cid])
        self.assertEqual(self.db.get_card(cid)["status"], "obsolete")

        # Reopen when reopen_if_applied=True (e.g. recurring health alert)
        a3, _ = self.db.upsert_card("k1", "health", "Health", "Fix?", {}, reopen_if_applied=True)
        self.assertEqual(a3, "reopened")
        self.assertEqual(self.db.get_card(cid)["status"], "pending")

    def test_server_side_undo_window_and_expiry(self):
        _, cid = self.db.upsert_card("k2", "person", "Dava", "Keep?", {})
        t0 = datetime.datetime(2026, 12, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
        st, card = self.db.decide(cid, "approve", text="Owner at Byrd", undo_seconds=6, now=t0)
        self.assertEqual(st, "ok")
        self.assertEqual(card["status"], "decided")
        self.assertEqual(card["decision_text"], "Owner at Byrd")

        # Undo within 6s succeeds
        ust, ucard = self.db.undo(cid, now=t0 + datetime.timedelta(seconds=3))
        self.assertEqual(ust, "ok")
        self.assertEqual(ucard["status"], "pending")

        # Decide again and let window expire -> undo fails
        self.db.decide(cid, "approve", undo_seconds=6, now=t0)
        ust2, _ = self.db.undo(cid, now=t0 + datetime.timedelta(seconds=10))
        self.assertEqual(ust2, "expired")

    def test_concurrent_decide_allows_exactly_one_winner(self):
        _, cid = self.db.upsert_card("k3", "duplicate", "Bird -> Byrd", "Merge?", {})
        results = []
        barrier = threading.Barrier(6)

        def worker(idx):
            barrier.wait()
            st, _ = self.db.decide(cid, "merge" if idx % 2 == 0 else "keep_both")
            results.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("conflict"), 5)

    def test_dry_run_finalize_and_replay_and_awaiting_agent(self):
        _, c1 = self.db.upsert_card("d1", "person", "A", "Keep?", {})
        _, c2 = self.db.upsert_card("d2", "person", "B", "Keep?", {})
        t0 = datetime.datetime(2026, 12, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
        self.db.decide(c1, "approve", dry_run=True, undo_seconds=6, now=t0)
        self.db.decide(c2, "approve", text="She is CEO", dry_run=True, undo_seconds=6, now=t0)

        moved = self.db.finalize_due_decisions(dry_run=True, now=t0 + datetime.timedelta(seconds=7))
        self.assertEqual(len(moved), 2)
        self.assertEqual(self.db.get_card(c1)["status"], "dry_run_done")
        self.assertEqual(self.db.get_card(c2)["status"], "dry_run_done")

        # Replay into live mode separates deterministic vs awaiting_agent
        n = self.db.replay_dry_run()
        self.assertEqual(n, 2)
        self.assertEqual(self.db.get_card(c1)["status"], "decided")
        self.assertEqual(self.db.get_card(c2)["status"], "awaiting_agent")
        self.assertEqual(self.db.stats()["awaiting_agent"], 1)

    def test_refresh_stale_card_sets_note_updated_badge(self):
        _, cid = self.db.upsert_card("s1", "company", "Byrd", "Keep?", {"body": "old"}, source_sha256="aaa")
        self.db.decide(cid, "approve")
        self.db.refresh_stale_card(cid, {"body": "new"}, "bbb")
        card = self.db.get_card(cid)
        self.assertEqual(card["status"], "pending")
        self.assertEqual(card["source_sha256"], "bbb")
        self.assertTrue(card["payload"]["note_updated"])

    def test_skip_cycles_card_to_back_of_pending_queue_and_undo_restores_front(self):
        _, c1 = self.db.upsert_card("sk1", "person", "First", "Keep First?", {}, priority=10)
        _, c2 = self.db.upsert_card("sk2", "person", "Second", "Keep Second?", {}, priority=20)
        self.assertEqual([c["id"] for c in self.db.list_pending()], [c1, c2])

        st, skipped = self.db.decide(c1, "skip")
        self.assertEqual(st, "ok")
        self.assertEqual(skipped["status"], "pending")
        self.assertTrue(skipped["payload"].get("skipped"))
        # c1 moved to back of queue, still pending and visible
        self.assertEqual([c["id"] for c in self.db.list_pending()], [c2, c1])

        # Undo restores c1 back to the front
        ust, restored = self.db.undo(c1)
        self.assertEqual(ust, "ok")
        self.assertFalse(restored["payload"].get("skipped", False))
        self.assertEqual([c["id"] for c in self.db.list_pending()], [c1, c2])


class TestValidatorScannerAndServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = _make_sample_vault(Path(self.tmp.name) / "vault")
        self.db = validator_db.ValidatorDB(Path(self.tmp.name) / "validator.sqlite")
        self.server = validator_server.create_server(
            self.vault, host="127.0.0.1", port=0, db=self.db, dry_run=True
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.validator_app.stop_background_worker()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_scan_builds_duplicate_speaker_and_person_cards(self):
        counts = validator_scan.scan_vault_to_db(self.vault, self.db, state_dir=self.tmp.name)
        self.assertGreaterEqual(counts["created"], 3)
        cards = self.db.list_pending()
        kinds = {c["kind"] for c in cards}
        self.assertIn("duplicate", kinds)
        self.assertIn("speaker", kinds)
        self.assertIn("person", kinds)

        # Verify speaker card extracted verbatim quotes and guesses
        sp = next(c for c in cards if c["kind"] == "speaker")
        speakers = sp["payload"]["unknown_speakers"]
        self.assertEqual(len(speakers), 2)
        self.assertTrue(any("QuickBooks" in q for s in speakers for q in s["quotes"]))
        self.assertTrue(any(s["guess"] for s in speakers))

        # Verify person card has missing prompts and transcript snippet
        pe = next(c for c in cards if c["kind"] == "person")
        self.assertTrue(pe["payload"]["missing_prompts"])
        self.assertIsNotNone(pe["payload"]["snippet"])

    def test_http_endpoints_and_409_conflict_and_undo(self):
        validator_scan.scan_vault_to_db(self.vault, self.db, state_dir=self.tmp.name)

        code, html = self._req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Context Validator", html)

        code, raw = self._req("GET", "/api/cards")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertEqual(data["mode"], "dry_run")
        cid = data["cards"][0]["id"]

        # First decide succeeds
        code, raw = self._req("POST", "/api/cards/%s/decide" % cid, {"action": "approve", "text": "Great"})
        self.assertEqual(code, 200)
        self.assertIn("DRY RUN", json.loads(raw)["preview"])

        # Second decide on same card returns 409 Conflict
        code, _ = self._req("POST", "/api/cards/%s/decide" % cid, {"action": "delete"})
        self.assertEqual(code, 409)

        # Undo succeeds immediately
        code, _ = self._req("POST", "/api/cards/%s/undo" % cid, {})
        self.assertEqual(code, 200)

        # Reset dry-run works
        code, _ = self._req("POST", "/api/dry-run/reset", {})
        self.assertEqual(code, 200)


if __name__ == "__main__":
    unittest.main()
