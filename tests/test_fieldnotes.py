"""Unit tests for switchboard/fieldnotes.py (deterministic verbatim ETHNOGRAPHIC_FIELDNOTES.md append)."""
import hashlib
import os
import tempfile
import unittest
from types import SimpleNamespace

from switchboard import barrier, fieldnotes
from switchboard.store import Store


class FieldnotesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,updated_at) VALUES(?,?,0,0,?)",
            ("alpha", "Alpha", "2026-12-09T00:00:00Z"),
        )
        self.hub = SimpleNamespace(s=self.store)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_verbatim_append_sequential_entry_and_zero_prior_byte_alteration(self):
        p = os.path.join(self.tmp.name, "ETHNOGRAPHIC_FIELDNOTES.md")
        seed = (
            "# Fieldnotes\n\n"
            "## Entry 164 — `2026-12-08 19:43 PST`\n\nprior text with weird  spaces\t& bytes\n\n"
            "---\n\n"
            "## Entry 165 — `2026-12-09 15:53 PST`\n\nlast prior entry (no trailing newline)"
        ).encode("utf-8")
        with open(p, "wb") as f:
            f.write(seed)

        verbatim_1 = (
            "ethnographic note -- raw unclamped talking space\n"
            "keep typos like ethnogrpahic and   spacing   EXACTLY as typed!\n"
            "zero formal-logic clamping here."
        )
        r1 = fieldnotes.append_fieldnote(p, verbatim_1, ts=1_765_324_800)
        self.assertEqual(r1["path"], os.path.abspath(p))
        self.assertEqual(r1["entry"], 166)

        after_1 = open(p, "rb").read()
        # Hard invariant: zero alteration of prior bytes
        self.assertEqual(after_1[:len(seed)], seed)
        appended_1 = after_1[len(seed):]
        self.assertEqual(r1["bytes_written"], len(appended_1))
        self.assertEqual(r1["sha256"], hashlib.sha256(appended_1).hexdigest())
        self.assertEqual(r1["file_sha256"], hashlib.sha256(after_1).hexdigest())
        self.assertIn("## Entry 166 — `", appended_1.decode("utf-8"))
        self.assertIn(verbatim_1, appended_1.decode("utf-8"))

        # Sequential Entry 167 preserves all prior bytes including Entry 166 identically
        verbatim_2 = "Ethnographic Note: second sequential verbatim entry"
        r2 = fieldnotes.append_fieldnote(p, verbatim_2, ts=1_765_324_860)
        self.assertEqual(r2["entry"], 167)
        after_2 = open(p, "rb").read()
        self.assertEqual(after_2[:len(after_1)], after_1)
        appended_2 = after_2[len(after_1):]
        self.assertEqual(r2["bytes_written"], len(appended_2))
        self.assertEqual(r2["sha256"], hashlib.sha256(appended_2).hexdigest())
        self.assertIn("## Entry 167 — `", appended_2.decode("utf-8"))
        self.assertIn(verbatim_2, appended_2.decode("utf-8"))

    def test_prefix_hook_ignores_non_matching_text_and_dedupes_matches(self):
        p = os.path.join(self.tmp.name, "custom", "ETHNOGRAPHIC_FIELDNOTES.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p)

        # Non-matching text (including unrelated ethn* words or mid-sentence mentions) is strictly ignored
        self.assertFalse(fieldnotes.matches_ethnographic_prefix("normal status check"))
        self.assertFalse(fieldnotes.matches_ethnographic_prefix("ethnic note about something"))
        self.assertFalse(fieldnotes.matches_ethnographic_prefix("ethanol note from lab"))
        self.assertFalse(fieldnotes.matches_ethnographic_prefix("we discussed ethnographic note earlier"))
        self.assertIsNone(fieldnotes.maybe_append_from_owner(self.hub, "alpha", "normal status check"))
        self.assertFalse(os.path.exists(p))

        # Case-insensitive "Ethnographic Note" and fast-typed transpositions ("ethnogrpahic", "ethngrnophic") match
        self.assertTrue(fieldnotes.matches_ethnographic_prefix("Ethnographic Note -- hello"))
        self.assertTrue(fieldnotes.matches_ethnographic_prefix("  ethnogrpahic note: typo still works"))
        self.assertTrue(fieldnotes.matches_ethnographic_prefix("ethngrnophic note -- fast-typed dedication"))
        self.assertTrue(fieldnotes.matches_ethnographic_prefix("Owner ethngrnophic notes: verbatim"))

        res = fieldnotes.maybe_append_from_owner(self.hub, "alpha", "Ethnographic Note -- first live note")
        self.assertIsNotNone(res)
        self.assertEqual(res["entry"], 1)
        self.assertTrue(os.path.isfile(p))

        # Idempotent re-scan of the exact same owner text does not duplicate Entry 1
        self.assertIsNone(fieldnotes.maybe_append_from_owner(self.hub, "alpha", "Ethnographic Note -- first live note"))
        st = fieldnotes.status(self.hub, "alpha")
        self.assertEqual(st["last_entry"], 1)
        self.assertTrue(st["configured"])

        # Barrier routes opened for project agents
        self.assertTrue(barrier.agent_may("GET", "/api/fieldnotes", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/fieldnotes", project="alpha"))


if __name__ == "__main__":
    unittest.main()
