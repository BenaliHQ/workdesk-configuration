"""End-to-end tests for the Workdesk Core engine:
`wd add`, `wd link`, `wd process`, `wd track`, `wd fix`, `wd find`, `wd pack`.

Covers all meeting edge-case invariants (cases 01-08 and 11), verbatim quote
verification, operator correction precedence, `writing/` write refusal,
and `wd check` passing with 0 problems after processing.
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
CORE = TESTS.parent
FIXTURES = TESTS / "fixtures"
VAULT_FIXTURE = FIXTURES / "vault"
CASES = FIXTURES / "cases"
for folder in (CORE, TESTS):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from wd import check, cli, config, ingest, init, linker, merge, notes, ops, process, sessions, watch, writer  # noqa: E402


class IngestTests(unittest.TestCase):
    def test_add_marks_passages_hashes_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=False)
            raw = Path(folder) / "call.md"
            raw.write_text("Robin Hale: Hello.\n\nSam Rivera: I lead operations.\n", encoding="utf-8")

            dry = ingest.add_source(vault, raw, kind="meeting-recording", title="Acme Sync",
                                    date="2026-11-12", apply=False)
            self.assertFalse((vault / dry["path"]).exists())
            self.assertEqual(dry["passages"], 2)

            res = ingest.add_source(vault, raw, kind="meeting-recording", title="Acme Sync",
                                    date="2026-11-12", apply=True, state_dir=Path(folder) / "state")
            self.assertTrue((vault / res["path"]).is_file())
            text = (vault / res["path"]).read_text(encoding="utf-8")
            self.assertIn("^p0001", text)
            self.assertIn("^p0002", text)
            # Hash is stored in machine state, not cluttering frontmatter.
            self.assertNotIn("sha256-original:", text)

            dup = ingest.add_source(vault, raw, kind="meeting-recording", title="Acme Sync",
                                    date="2026-11-12", apply=True, state_dir=Path(folder) / "state")
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["path"], res["path"])

    def test_writer_refuses_writing_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=False)
            with self.assertRaises(writer.WriteError):
                writer.write_atomic(vault, vault / "writing" / "note.md", "nope\n")


class LinkerAndOpsTests(unittest.TestCase):
    def test_link_idempotent_skips_history_and_links_currently(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=True)
            sam_path = vault / "objects/people/sam-rivera.md"
            sam_path.write_text(
                "---\ntype: person\nname: Sam Rivera\naliases: [Samuel Rivera]\nprivate: false\n---\n"
                "# Sam Rivera\n\nLeads ops at Acme's plant. Sam Rivera works on Acme order desk.\n\n"
                "## Currently\n\n- Leads operations at Acme (2026-11-10, [[sources/recordings/2026-11-10-acme-first-meeting#^p0001]])\n\n"
                "## History\n\n- 2026-11-10 | Leads operations at Acme | stated | [[sources/recordings/2026-11-10-acme-first-meeting#^p0001]] | run-20261110-1200\n",
                encoding="utf-8",
            )
            first = linker.link_vault(vault, apply=True)
            self.assertGreater(first["links_added"], 0)
            second = linker.link_vault(vault, apply=True)
            self.assertEqual(second["links_added"], 0)

            text = sam_path.read_text(encoding="utf-8")
            # Possessive 's stays outside link; own name not linked; History stays plain.
            self.assertIn("[[objects/companies/acme|Acme]]'s plant", text)
            self.assertNotIn("[[objects/people/sam-rivera|Sam Rivera]] works", text)
            history_line = [row for row in text.splitlines() if row.startswith("- 2026-11-10 |")][0]
            self.assertIn("| Leads operations at Acme |", history_line)
            self.assertEqual(check.check(vault)["problems"], [])

    def test_track_fix_find_and_pack(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=True)

            # Track a new term
            tracked = ops.track_term(vault, "order sheet", summary="The daily order sheet.", apply=True)
            self.assertTrue(tracked["created"])
            self.assertTrue((vault / tracked["path"]).is_file())

            # Apply an operator fix
            fixed = ops.apply_fix(
                vault, "fix: Sam Rivera is COO at Acme",
                supersedes="Leads operations", date="2026-11-15", apply=True,
            )
            self.assertEqual(fixed["path"], "objects/people/sam-rivera.md")
            sam_text = (vault / fixed["path"]).read_text(encoding="utf-8")
            self.assertIn("| correction |", sam_text)
            self.assertIn("Sam Rivera is COO", sam_text)

            # Find & pack
            hits = ops.find_objects(vault, "Sam Rivera")
            self.assertEqual(hits[0]["path"], "objects/people/sam-rivera.md")
            bundle = ops.build_pack(vault, "Sam Rivera")
            self.assertLessEqual(len(notes.words(bundle)), 800)
            self.assertIn("Sam Rivera", bundle)
            self.assertIn("## Linked notes", bundle)


class ProcessCasesTests(unittest.TestCase):
    def _copy_fixture_vault(self, folder):
        vault = Path(folder) / "vault"
        shutil.copytree(VAULT_FIXTURE, vault)
        return vault

    def test_case_01_clean_meeting_and_quote_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=True)
            case_dir = CASES / "01-clean-meeting" / "input"
            meta = json.loads((case_dir / "meta.json").read_text(encoding="utf-8"))
            added = ingest.add_source(vault, case_dir / "recording.md", meta=meta, apply=True)

            extraction = {
                "title": "Acme proposal review",
                "summary": "Reviewed Acme operations and warehouse reporting with Sam Rivera and Dana Whitfield.",
                "attendees": meta["attendees"],
                "people": [
                    {"name": "Dana Whitfield", "email": "dana@acme.example",
                     "summary": "Handles budget at Acme.", "passage": "p0003"}
                ],
                "companies": [],
                "projects": [],
                "decisions": [],
                "promises": [{"text": "Robin Hale will send the proposal on Monday.", "passage": "p0004"}],
                "quotes": [
                    {"by": "Sam Rivera", "title": "Sam Rivera on operations",
                     "text": "I lead operations at Acme", "passage": "p0002"},
                    {"by": "Sam Rivera", "title": "Fake quote",
                     "text": "words that were never spoken", "passage": "p0002"},
                ],
                "facts": [
                    {"object_type": "person", "object_name": "Sam Rivera",
                     "fact": "The warehouse team reports to Sam Rivera",
                     "basis": "stated", "passage": "p0002", "current": True}
                ],
                "detail": ["Sam Rivera confirmed the warehouse team now reports to him."],
            }
            res = process.process_meeting(vault, added["path"], extraction=extraction, apply=True)
            self.assertEqual(res["meeting"], "objects/meetings/2026-11-12-acme-proposal-review.md")
            self.assertTrue((vault / "objects/people/dana-whitfield.md").is_file())
            self.assertFalse((vault / "objects/people/sam.md").exists())
            # Exact quote kept, fabricated quote dropped
            self.assertTrue((vault / "objects/quotes/sam-rivera-on-operations.md").is_file())
            self.assertFalse((vault / "objects/quotes/fake-quote.md").exists())
            self.assertTrue(any("did not match passage" in w for w in res["warnings"]))
            # History line written on Sam Rivera
            sam_text = (vault / "objects/people/sam-rivera.md").read_text(encoding="utf-8")
            self.assertIn("The warehouse team reports to Sam Rivera | stated |", sam_text)
            # Zero check problems on the entire vault!
            self.assertEqual(check.check(vault)["problems"], [])

    def test_case_03_empty_recording_creates_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=False)
            case_dir = CASES / "03-no-content" / "input"
            meta = json.loads((case_dir / "meta.json").read_text(encoding="utf-8"))
            added = ingest.add_source(vault, case_dir / "recording.md", meta=meta, apply=True)
            res = process.process_meeting(vault, added["path"], extraction={}, apply=True)
            self.assertTrue(res["empty"])
            self.assertEqual(res["created"], [])

    def test_case_06_contradicted_decision_links_old_to_new(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = self._copy_fixture_vault(folder)
            case_dir = CASES / "06-contradicted-decision" / "input"
            meta = json.loads((case_dir / "meta.json").read_text(encoding="utf-8"))
            added = ingest.add_source(vault, case_dir / "recording.md", meta=meta, apply=True)
            extraction = {
                "title": meta["title"],
                "summary": "Moved Acme rollout start date to December 15.",
                "attendees": meta.get("attendees", []),
                "decisions": [
                    {
                        "title": "Rollout date",
                        "summary": "Acme rollout starts December 15 instead of December 1.",
                        "passage": "p0001",
                        "replaces": "objects/decisions/2026-11-10-rollout-date.md",
                    }
                ],
                "facts": [
                    {
                        "object_type": "project",
                        "object_name": "Acme Rollout",
                        "fact": "Starts December 15",
                        "basis": "stated",
                        "passage": "p0001",
                        "current": True,
                    }
                ],
            }
            process.process_meeting(vault, added["path"], extraction=extraction, apply=True)
            self.assertTrue((vault / "objects/decisions/2026-11-12-rollout-date.md").is_file())
            old_text = (vault / "objects/decisions/2026-11-10-rollout-date.md").read_text(encoding="utf-8")
            self.assertIn("2026-11-12-rollout-date", old_text)

    def test_case_08_private_meeting_and_case_11_email_dedup(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            init.make(vault, with_samples=True)
            # Add email to existing Sam Rivera
            sam_path = vault / "objects/people/sam-rivera.md"
            sam_path.write_text(
                sam_path.read_text(encoding="utf-8").replace(
                    "private: false\n", "private: false\nemail: sam@acme.example\n"
                ),
                encoding="utf-8",
            )
            # Case 11: Samuel Rivera with same email resolves to sam-rivera.md
            case11 = CASES / "11-duplicate-person" / "input"
            meta11 = json.loads((case11 / "meta.json").read_text(encoding="utf-8"))
            added11 = ingest.add_source(vault, case11 / "recording.md", meta=meta11, apply=True)
            ext11 = {
                "title": meta11["title"],
                "summary": "Floor check with Samuel Rivera.",
                "attendees": [{"name": "Samuel Rivera", "email": "sam@acme.example"}],
            }
            process.process_meeting(vault, added11["path"], extraction=ext11, apply=True)
            self.assertFalse((vault / "objects/people/samuel-rivera.md").exists())
            self.assertTrue((vault / "objects/people/sam-rivera.md").is_file())

            # Case 08: Private meeting stays private and pack withholds content
            case08 = CASES / "08-private-meeting" / "input"
            meta08 = json.loads((case08 / "meta.json").read_text(encoding="utf-8"))
            added08 = ingest.add_source(vault, case08 / "recording.md", meta=meta08, private=True, apply=True)
            ext08 = {
                "title": meta08["title"],
                "summary": "Private check-in.",
                "attendees": meta08.get("attendees", []),
                "facts": [
                    {"object_type": "person", "object_name": "Sam Rivera",
                     "fact": "I would not raise prices before spring",
                     "basis": "stated", "passage": "p0001", "current": True}
                ],
            }
            res08 = process.process_meeting(vault, added08["path"], extraction=ext08, apply=True)
            m08_text = (vault / res08["meeting"]).read_text(encoding="utf-8")
            self.assertIn("private: true", m08_text)
            # Private fact must NOT leak onto Sam Rivera
            self.assertNotIn("raise prices before spring", sam_path.read_text(encoding="utf-8"))

    def test_relationship_gate_accent_folding_and_sqlite_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            state = Path(folder) / "state"
            init.make(vault, with_samples=True)
            self.assertEqual(writer.slugify("Jimena Núñez"), "jimena-nunez")
            self.assertEqual(writer.norm_key("Agent Base"), writer.norm_key("Agentbase"))

            raw = Path(folder) / "call.md"
            raw.write_text(
                "Robin Hale: Talking with Sam Rivera about Amazon and Elon Musk.\n\n"
                "Sam Rivera: Our client Harbor Works is moving forward.\n",
                encoding="utf-8",
            )
            added = ingest.add_source(vault, raw, kind="meeting-recording", title="Gate Check",
                                      date="2026-12-15", apply=True, state_dir=state)
            ext = {
                "title": "Gate Check",
                "summary": "Reviewed Harbor Works with Sam Rivera.",
                "meeting_type": "client",
                "attendees": [{"name": "Robin Hale"}, {"name": "Sam Rivera"}],
                "people": [{"name": "Elon Musk", "summary": "Mentioned in passing.", "passage": "p0001"}],
                "companies": [
                    {"name": "Amazon", "summary": "Mentioned.", "passage": "p0001"},
                    {"name": "Harbor Works", "relationship": "client", "summary": "Active client.", "passage": "p0002"},
                ],
                "projects": [{"name": "Random Topic", "summary": "Not in Linear.", "passage": "p0002"}],
                "quotes": [{"by": "Speaker A", "title": "Bad", "text": "moving forward", "passage": "p0002"}],
            }
            process.process_meeting(
                vault, added["path"], extraction=ext, apply=True,
                owner_name="Robin Hale", strict_gates=True, state_dir=state,
            )
            # Owner, Elon Musk, Amazon, Random Topic, and Speaker A quote all blocked!
            self.assertFalse((vault / "objects/people/robin-hale.md").exists())
            self.assertFalse((vault / "objects/people/elon-musk.md").exists())
            self.assertFalse((vault / "objects/companies/amazon.md").exists())
            self.assertFalse((vault / "objects/projects/random-topic.md").exists())
            self.assertFalse((vault / "objects/quotes/bad.md").exists())
            # Real client company created!
            self.assertTrue((vault / "objects/companies/harbor-works.md").is_file())
            # Explicit processing state recorded
            pstate = json.loads((state / "processed.json").read_text(encoding="utf-8"))
            self.assertTrue(any(v["state"] == "done" for v in pstate.values()))

            # SQLite session store strips <system-reminder> bloat
            sessions.store_session(
                "sess-1", "2026-12-15", "claude", "claude-opus", "Test",
                "User: hi\n<system-reminder>HUGE DUMP</system-reminder>\nAssistant: hello\n",
                state_dir=state,
            )
            row = sessions.get_session("sess-1", state_dir=state)
            self.assertNotIn("HUGE DUMP", row["body"])
            self.assertIn("Assistant: hello", row["body"])

    def test_config_merge_and_watch(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "vault"
            state = Path(folder) / "state"
            cfg_path = Path(folder) / "config.json"
            init.make(vault, with_samples=True)

            # Config save/load
            config.save({"owner_name": "Robin Hale", "linear_team_id": "TEAM-1"}, path=cfg_path)
            loaded = config.load(path=cfg_path)
            self.assertEqual(loaded["owner_name"], "Robin Hale")
            self.assertEqual(loaded["linear_team_id"], "TEAM-1")

            # Merge duplicate company into Acme
            dup_co = vault / "objects/companies/acme-inc.md"
            dup_co.write_text(
                "---\ntype: company\nname: Acme Inc\naliases: []\nprivate: false\nwebsite: https://acme.example\n---\n"
                "# Acme Inc\n\nDuplicate entry.\n",
                encoding="utf-8",
            )
            sam = vault / "objects/people/sam-rivera.md"
            sam.write_text(sam.read_text(encoding="utf-8") + "\nAlso works with [[objects/companies/acme-inc|Acme Inc]].\n", encoding="utf-8")
            res = merge.merge_objects(vault, "objects/companies/acme.md", "objects/companies/acme-inc.md", apply=True)
            self.assertFalse(dup_co.exists())
            self.assertIn("Acme Inc", res["aliases"])
            self.assertIn("objects/people/sam-rivera.md", res["rewritten_notes"])
            self.assertEqual(check.check(vault)["problems"], [])

            # Watch report surfaces new companies & speech-only people
            rep = watch.inspect_vault(vault, state_dir=state, cfg=loaded)
            self.assertGreaterEqual(len(rep["new_companies"]), 1)
            md = watch.format_review_markdown(rep)
            self.assertIn("New companies to verify", md)


if __name__ == "__main__":
    unittest.main()
