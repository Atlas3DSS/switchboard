"""Unit tests for switchboard/fieldnotes.py (deterministic verbatim ETHNOGRAPHIC_FIELDNOTES.md append)."""
import hashlib
import json
import os
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from switchboard import barrier, fieldnotes
from switchboard.store import Store


class FieldnotesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,match,updated_at) VALUES(?,?,0,0,?,?)",
            ("alpha", "Alpha", json.dumps({"cwd": [self.tmp.name]}), "2026-12-09T00:00:00Z"),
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
        fieldnotes.set_fieldnote_path(self.store, "alpha", p, actor="owner")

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

    def test_fenced_entry_heading_example_does_not_jump_numbering(self):
        p = os.path.join(self.tmp.name, "FENCED_FIELDNOTES.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p, actor="owner")
        r1 = fieldnotes.append_fieldnote(p, "Quoted Markdown example:\n```markdown\n## Entry 40\n```")
        r2 = fieldnotes.append_fieldnote(p, "Back to observations.\n```unclosed fence typo")
        r3 = fieldnotes.append_fieldnote(p, "Still sequential after unclosed fence.")
        self.assertEqual((r1["entry"], r2["entry"], r3["entry"]), (1, 2, 3))
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

    def test_unclosed_fence_never_pairs_across_separate_entries(self):
        # Regression (GATE_2A): an unclosed/odd fence in Entry 1 must never pair with a fence in Entry 2
        # and swallow `## Entry 2`, which previously caused three consecutive appends to number `1, 2, 2`.
        p1 = os.path.join(self.tmp.name, "CROSS_ENTRY_FENCE_1.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p1, actor="owner")
        a1 = fieldnotes.append_fieldnote(p1, "Entry one opens a fence without closing:\n```markdown\nleft open")
        a2 = fieldnotes.append_fieldnote(p1, "Entry two has a real closed fence:\n```python\nprint(1)\n```\ndone")
        a3 = fieldnotes.append_fieldnote(p1, "Entry three must be numbered 3, never repeating 2.")
        self.assertEqual((a1["entry"], a2["entry"], a3["entry"]), (1, 2, 3))
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

        # Also check bare unclosed fences in consecutive entries (odd + odd across separate entries)
        p2 = os.path.join(self.tmp.name, "CROSS_ENTRY_FENCE_2.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p2, actor="owner")
        b1 = fieldnotes.append_fieldnote(p2, "First bare unclosed:\n```")
        b2 = fieldnotes.append_fieldnote(p2, "Second bare unclosed:\n```")
        b3 = fieldnotes.append_fieldnote(p2, "Third entry after two bare unclosed fences.")
        self.assertEqual((b1["entry"], b2["entry"], b3["entry"]), (1, 2, 3))
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

    def test_unclosed_fence_with_literal_entry_heading_does_not_jump_numbering(self):
        # Exact REF_CDX_COLLAR_V1 regression: bare `## Entry 40` inside an unclosed tilde fence must never
        # count as a top-level entry heading (`[1, 2, 3]`, never `[1, 41, 42]`).
        p1 = os.path.join(self.tmp.name, "UNCLOSED_TILDE_HEADING.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p1, actor="owner")
        nums1 = [fieldnotes.append_fieldnote(p1, s)["entry"] for s in ("~~~md\n## Entry 40", "entry two", "entry three")]
        self.assertEqual(nums1, [1, 2, 3])
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

        # Even `---` + bare `## Entry 40` (no timestamp) inside an unclosed fence must not jump numbering
        p2 = os.path.join(self.tmp.name, "UNCLOSED_SEP_HEADING.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p2, actor="owner")
        nums2 = [
            fieldnotes.append_fieldnote(p2, s)["entry"]
            for s in ("~~~md\n---\n## Entry 40", "entry two", "entry three")
        ]
        self.assertEqual(nums2, [1, 2, 3])
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

        # Three consecutive appends starting with an unclosed backtick fence
        p3 = os.path.join(self.tmp.name, "UNCLOSED_BT_SEQ.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p3, actor="owner")
        nums3 = [fieldnotes.append_fieldnote(p3, s)["entry"] for s in ("```py\nhello", "entry two", "entry three")]
        self.assertEqual(nums3, [1, 2, 3])
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

        # Closed fence quoting a full timestamped entry heading must also stay fenced
        p4 = os.path.join(self.tmp.name, "CLOSED_TS_HEADING.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p4, actor="owner")
        nums4 = [
            fieldnotes.append_fieldnote(p4, s)["entry"]
            for s in ("```md\n## Entry 40 — `2026-12-08 19:43 PST`\n```", "entry two", "entry three")
        ]
        self.assertEqual(nums4, [1, 2, 3])
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3)

    def test_d03_quoted_timestamped_headings_and_legacy_files(self):
        # D03: all four REF_CDX_V2_VERDICT cases + unfenced & spoofed marker + legacy unmarked files
        cases = (
            ("closed_quoted_entry.md", ("```md\n---\n\n## Entry 40 — `2026-12-10 01:00 PST`\n```", "entry two", "entry three")),
            ("unclosed_quoted_entry.md", ("```md\n---\n\n## Entry 40 — `2026-12-10 01:00 PST`", "entry two", "entry three")),
            ("bare_tilde.md", ("~~~md\n## Entry 40", "entry two", "entry three")),
            ("unclosed_py.md", ("```py\nhello", "entry two", "entry three")),
            ("unfenced_quoted_entry.md", ("---\n\n## Entry 40 — `2026-12-10 01:00 PST`", "entry two", "entry three")),
            (
                "spoofed_marker.md",
                (
                    "<!-- sb-fieldnote-entry:40 chars=6 -->\n## Entry 40 — `2026-12-10 01:00 PST`\n\nhello\n",
                    "entry two",
                    "entry three",
                ),
            ),
        )
        for fname, seq in cases:
            p = os.path.join(self.tmp.name, fname)
            fieldnotes.set_fieldnote_path(self.store, "alpha", p, actor="owner")
            nums = [fieldnotes.append_fieldnote(p, s)["entry"] for s in seq]
            self.assertEqual(nums, [1, 2, 3], fname)
            self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 3, fname)
            # Verbatim body preserved identically on disk
            raw = open(p, "r", encoding="utf-8").read()
            self.assertIn(seq[0], raw, fname)

        # Legacy file WITHOUT any appender comment markers containing a closed fenced quoted entry still parses cleanly
        legacy_p = os.path.join(self.tmp.name, "LEGACY_CLOSED_QUOTED.md")
        legacy_seed = (
            "## Entry 1 — `2026-12-09 10:00 PST`\n\n"
            "```md\n---\n\n## Entry 40 — `2026-12-09 01:00 PST`\n```\n"
        ).encode("utf-8")
        with open(legacy_p, "wb") as f:
            f.write(legacy_seed)
        r2 = fieldnotes.append_fieldnote(legacy_p, "entry two")
        r3 = fieldnotes.append_fieldnote(legacy_p, "entry three")
        self.assertEqual((r2["entry"], r3["entry"]), (2, 3))
        self.assertEqual(open(legacy_p, "rb").read()[:len(legacy_seed)], legacy_seed)

        # Legacy file WITHOUT markers containing an unclosed fence followed by new appends increments cleanly
        legacy_u = os.path.join(self.tmp.name, "LEGACY_UNCLOSED.md")
        legacy_u_seed = (
            "## Entry 1 — `2026-12-09 10:00 PST`\n\n"
            "```md\n---\n\n## Entry 40 — `2026-12-09 01:00 PST`\n"
        ).encode("utf-8")
        with open(legacy_u, "wb") as f:
            f.write(legacy_u_seed)
        u2 = fieldnotes.append_fieldnote(legacy_u, "entry two")
        u3 = fieldnotes.append_fieldnote(legacy_u, "entry three")
        self.assertEqual((u2["entry"], u3["entry"]), (2, 3))
        self.assertEqual(open(legacy_u, "rb").read()[:len(legacy_u_seed)], legacy_u_seed)

    def test_owner_hook_does_not_drop_distinct_substring_note(self):
        p = os.path.join(self.tmp.name, "SUBSTR_FIELDNOTES.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p, actor="owner")
        short = "Ethnographic note: The handle feels warm."
        longer = short + " It cooled after a minute."
        r1 = fieldnotes.maybe_append_from_owner(self.hub, "alpha", longer)
        r2 = fieldnotes.maybe_append_from_owner(self.hub, "alpha", short)
        self.assertIsNotNone(r1)
        self.assertIsNotNone(r2)
        self.assertEqual((r1["entry"], r2["entry"]), (1, 2))
        # Exact duplicates of either earlier entry are still ignored even with empty SETTING_SEEN
        self.store.set_setting(fieldnotes.SETTING_SEEN, [])
        self.assertIsNone(fieldnotes.maybe_append_from_owner(self.hub, "alpha", longer))
        self.assertIsNone(fieldnotes.maybe_append_from_owner(self.hub, "alpha", short))
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_entry"], 2)

    def test_concurrent_owner_hook_submissions_append_once(self):
        p = os.path.join(self.tmp.name, "RACE_FIELDNOTES.md")
        fieldnotes.set_fieldnote_path(self.store, "alpha", p, actor="owner")
        workers = 8
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx in range(5):
                note = f"Ethnographic note: Observation number {idx}."
                gate = threading.Barrier(workers)

                def submit():
                    gate.wait(timeout=10)
                    return fieldnotes.maybe_append_from_owner(self.hub, "alpha", note)

                receipts = [f.result() for f in [pool.submit(submit) for _ in range(workers)]]
                written = [r for r in receipts if r is not None]
                self.assertEqual(len(written), 1, f"round {idx} wrote {len(written)} copies")
                self.assertEqual(written[0]["entry"], idx + 1)
        content = open(p, "r", encoding="utf-8").read()
        for idx in range(5):
            self.assertEqual(content.splitlines().count(f"Ethnographic note: Observation number {idx}."), 1)

    def test_f16_path_confinement_and_owner_only_destination_changes(self):
        proj_dir = os.path.join(self.tmp.name, "proj_alpha")
        outside_dir = os.path.join(self.tmp.name, "outside_escape")
        os.makedirs(proj_dir, exist_ok=True)
        os.makedirs(outside_dir, exist_ok=True)
        self.store.x("UPDATE projects SET match=? WHERE id='alpha'", (f'{{"cwd": "{proj_dir}"}}',))

        # Non-owner agent actor is refused from changing fieldnote destination path
        with self.assertRaises(PermissionError):
            fieldnotes.set_fieldnote_path(self.hub, "alpha", os.path.join(proj_dir, "notes.md"), actor="lead-1")

        # Even owner cannot point fieldnotes outside explicit project roots
        with self.assertRaises(PermissionError):
            fieldnotes.set_fieldnote_path(self.hub, "alpha", os.path.join(outside_dir, "evil.md"), actor="owner")

        # Symlink inside project pointing outside project is refused on set_path AND on write
        sym = os.path.join(proj_dir, "escape_link.md")
        os.symlink(os.path.join(outside_dir, "target.md"), sym)
        with self.assertRaises(PermissionError):
            fieldnotes.set_fieldnote_path(self.hub, "alpha", sym, actor="owner")
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(sym, "escape text", allowed_roots=[proj_dir])

        # Valid in-project path works cleanly
        good = os.path.join(proj_dir, "ETHNOGRAPHIC_FIELDNOTES.md")
        p = fieldnotes.set_fieldnote_path(self.hub, "alpha", good, actor="owner")
        self.assertEqual(p, os.path.realpath(good))
        r1 = fieldnotes.append_fieldnote(p, "in-project entry", allowed_roots=[proj_dir])
        self.assertEqual(r1["entry"], 1)

        # F16 V5: actor is explicitly required (no default owner), None rejected, and unrooted projects fail CLOSED
        with self.assertRaises(TypeError):
            fieldnotes.set_fieldnote_path(self.hub, "alpha", good)  # missing explicit actor
        with self.assertRaises(PermissionError):
            fieldnotes.set_fieldnote_path(self.hub, "alpha", good, actor=None)
        with self.assertRaises(PermissionError):
            fieldnotes._check_path_confined(good, [])
        with self.assertRaises(PermissionError):
            fieldnotes._check_path_confined(good, None)
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(good, "unconfined", allowed_roots=[])

        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,match,updated_at) VALUES('unrooted','Unrooted',0,0,'{}',?)",
            ("2026-12-09T00:00:00Z",),
        )
        with self.assertRaises(PermissionError):
            fieldnotes.set_fieldnote_path(self.hub, "unrooted", os.path.join(outside_dir, "arb.md"), actor="owner")
        with self.assertRaises(PermissionError):
            fieldnotes.maybe_append_from_owner(self.hub, "unrooted", "Ethnographic note: must fail without root")

    def test_f17_multiline_title_rejected_and_legacy_fenced_marker_stays_literal(self):
        p = os.path.join(self.tmp.name, "F17_TITLE.md")
        # Multiline title (\n or \r) must be rejected instead of splitting into body
        for bad_title in ("line1\nline2", "line1\r\nline2", "line1\rline2"):
            with self.assertRaises(ValueError):
                fieldnotes.append_fieldnote(p, "body text", title=bad_title)
        self.assertFalse(os.path.exists(p))

        # Single-line title works and preserves entry numbering
        r1 = fieldnotes.append_fieldnote(p, "first body", title="Single Line Title")
        self.assertEqual(r1["entry"], 1)

        # Legacy unmarked file with a literal framed marker inside a closed fence AND inside an unclosed fence
        for fname, seed_txt in (
            (
                "F17_LEGACY_CLOSED_MARKER.md",
                "## Entry 1 — `2026-12-09 10:00 PST`\n\n"
                "```md\n<!-- sb-fieldnote-entry:40 chars=6 -->\n## Entry 40 — `2026-12-09 01:00 PST`\n\nhello\n```\n",
            ),
            (
                "F17_LEGACY_UNCLOSED_MARKER.md",
                "## Entry 1 — `2026-12-09 10:00 PST`\n\n"
                "```md\n<!-- sb-fieldnote-entry:40 chars=6 prev=0000000000000000 -->\n"
                "## Entry 40 — `2026-12-09 01:00 PST`\n\nhello\n",
            ),
        ):
            lp = os.path.join(self.tmp.name, fname)
            seed_b = seed_txt.encode("utf-8")
            with open(lp, "wb") as f:
                f.write(seed_b)
            a2 = fieldnotes.append_fieldnote(lp, "entry two")
            a3 = fieldnotes.append_fieldnote(lp, "entry three")
            self.assertEqual((a2["entry"], a3["entry"]), (2, 3), fname)
            self.assertEqual(open(lp, "rb").read()[:len(seed_b)], seed_b, fname)

    def test_f17a_latin1_legacy_prefix_hashes_exact_raw_bytes(self):
        lp = os.path.join(self.tmp.name, "F17A_LATIN1.md")
        # Legacy Latin-1 bytes (0xe9 = é, 0x97 = em-dash in cp1252) that are invalid UTF-8
        seed_b = b"## Entry 1 \x97 2026-12-09\n\ncaf\xe9 legacy bytes\n"
        with open(lp, "wb") as f:
            f.write(seed_b)
        r2 = fieldnotes.append_fieldnote(lp, "entry two with café UTF-8")
        r3 = fieldnotes.append_fieldnote(lp, "entry three")
        self.assertEqual((r2["entry"], r3["entry"]), (2, 3))
        with open(lp, "rb") as rf:
            raw = rf.read()
        self.assertEqual(raw[:len(seed_b)], seed_b)  # zero prior-byte alteration
        # Every marker's prev=<16hex> MUST match exact SHA-256 of the raw on-disk prefix bytes before the marker!
        matches = list(re.finditer(rb"<!-- sb-fieldnote-entry:(\d+) chars=(\d+) prev=([0-9a-f]{16}) -->\n", raw))
        self.assertEqual(len(matches), 2)
        for m in matches:
            expect = hashlib.sha256(raw[:m.start()]).hexdigest()[:16].encode("ascii")
            self.assertEqual(m.group(3), expect)
        # Parser verifies raw prefix hashes cleanly
        parsed = list(fieldnotes._iter_entries(raw))
        self.assertEqual([num for num, _ in parsed], [1, 2, 3])

    def test_f17b_closed_legacy_fence_rejects_forged_matching_prev_hash_marker(self):
        # F17b: even a forged marker inside a CLOSED legacy fence whose prev=<16hex> matches exact
        # SHA-256 of the preceding bytes MUST stay literal inside the closed fence!
        for fname, forged_body_and_close in (
            (
                "F17B_CLOSED_SWALLOW.md",
                # Forged marker whose chars=10 spans across the closing ``` line
                lambda h: (
                    f"<!-- sb-fieldnote-entry:40 chars=10 prev={h} -->\n"
                    f"## Entry 40 — `2026-12-09 01:00 PST`\n\nhello\n```\n"
                ),
            ),
            (
                "F17B_CLOSED_NEXT_HEAD.md",
                # Forged marker followed by --- and fake Entry 41 before closing ```
                lambda h: (
                    f"<!-- sb-fieldnote-entry:40 chars=6 prev={h} -->\n"
                    f"## Entry 40 — `2026-12-09 01:00 PST`\n\nhello\n\n---\n\n"
                    f"## Entry 41 — `2026-12-09 01:05 PST`\n\nworld\n```\n"
                ),
            ),
        ):
            lp = os.path.join(self.tmp.name, fname)
            prefix = b"## Entry 1 \xe2\x80\x94 `2026-12-09 10:00 PST`\n\n```md\n"
            real_prev_hash = hashlib.sha256(prefix).hexdigest()[:16]
            seed_b = prefix + forged_body_and_close(real_prev_hash).encode("utf-8")
            with open(lp, "wb") as f:
                f.write(seed_b)
            # Only Entry 1 exists; forged Entry 40 must NOT escape the closed fence!
            self.assertEqual([num for num, _ in fieldnotes._iter_entries(seed_b)], [1], fname)
            a2 = fieldnotes.append_fieldnote(lp, "real entry two")
            a3 = fieldnotes.append_fieldnote(lp, "real entry three")
            self.assertEqual((a2["entry"], a3["entry"]), (2, 3), fname)
            self.assertEqual(open(lp, "rb").read()[:len(seed_b)], seed_b, fname)

    def test_f17b_two_appends_after_unclosed_legacy_fence_with_closed_fence_body_produces_2_3(self):
        # Exact V5 Shard 2 F17b regression: legacy Entry 1 with an unclosed fence followed by two real appends
        # (first containing its own balanced code fence) MUST number [2, 3], NEVER [2, 2]!
        lp = os.path.join(self.tmp.name, "F17B_UNCLOSED_TWO_APPENDS.md")
        seed = b"## Entry 1 \xe2\x80\x94 `2026-12-09 10:00 PST`\n\n```python\nunclosed legacy fence\n"
        with open(lp, "wb") as f:
            f.write(seed)
        r2 = fieldnotes.append_fieldnote(lp, "first append with closed block:\n```python\nx = 1\n```")
        r3 = fieldnotes.append_fieldnote(lp, "second append after fenced block")
        self.assertEqual([r2["entry"], r3["entry"]], [2, 3])
        with open(lp, "rb") as rf:
            raw = rf.read()
        self.assertEqual(raw[:len(seed)], seed)
        self.assertEqual([num for num, _ in fieldnotes._iter_entries(raw)], [1, 2, 3])

        # Also check plain append 2 + fenced append 3 + plain append 4 -> [2, 3, 4]
        lp2 = os.path.join(self.tmp.name, "F17B_UNCLOSED_THREE_APPENDS.md")
        with open(lp2, "wb") as f:
            f.write(seed)
        a2 = fieldnotes.append_fieldnote(lp2, "plain entry two")
        a3 = fieldnotes.append_fieldnote(lp2, "fenced entry three:\n```python\ny = 2\n```")
        a4 = fieldnotes.append_fieldnote(lp2, "plain entry four")
        self.assertEqual([a2["entry"], a3["entry"], a4["entry"]], [2, 3, 4])

    def test_f16_dirfd_o_nofollow_refuses_symlink_parent_and_target(self):
        proj = os.path.join(self.tmp.name, "proj_dirfd")
        outside = os.path.join(self.tmp.name, "outside_dirfd")
        os.makedirs(proj, exist_ok=True)
        os.makedirs(outside, exist_ok=True)
        # Symlink parent directory escaping authorized root must be refused
        sym_parent = os.path.join(proj, "sub")
        os.symlink(outside, sym_parent)
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(os.path.join(sym_parent, "notes.md"), "escape", allowed_roots=[proj])
        # Symlink target file inside authorized root must be refused even without allowed_roots
        sym_file = os.path.join(proj, "link.md")
        os.symlink(os.path.join(outside, "target.md"), sym_file)
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(sym_file, "escape", allowed_roots=[proj])
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(sym_file, "escape")
        # Real nested directory inside authorized root succeeds via dir_fd + O_NOFOLLOW + O_EXCL temp file
        ok_path = os.path.join(proj, "nested", "dir", "ETHNOGRAPHIC_FIELDNOTES.md")
        res = fieldnotes.append_fieldnote(ok_path, "confined nested note", allowed_roots=[proj])
        self.assertEqual(res["entry"], 1)
        self.assertTrue(os.path.isfile(ok_path))

    def test_f17b_unlabelled_code_fence_produces_2_3_and_f16_root_symlink_refused(self):
        # F17b V7: ordinary UNLABELLED fenced code block (```\nx = 1\n```) after unclosed legacy fence
        # MUST produce entry numbers [2, 3] (never [2, 2]) while forged closed-fence marker still stays [1]!
        lp_un = os.path.join(self.tmp.name, "F17B_UNLABELLED_FENCE.md")
        seed = b"## Entry 1 \xe2\x80\x94 `2026-12-09 10:00 PST`\n\n```\nunclosed legacy fence\n"
        with open(lp_un, "wb") as f:
            f.write(seed)
        r2 = fieldnotes.append_fieldnote(lp_un, "first append with unlabelled block:\n```\nx = 1\n```")
        r3 = fieldnotes.append_fieldnote(lp_un, "second append after unlabelled block")
        self.assertEqual([r2["entry"], r3["entry"]], [2, 3])
        with open(lp_un, "rb") as rf:
            raw = rf.read()
        self.assertEqual(raw[:len(seed)], seed)
        self.assertEqual([num for num, _ in fieldnotes._iter_entries(raw)], [1, 2, 3])

        # F16 V7: _open_real_dirfd_nofollow rejects symlink root or symlink ancestor directly
        real_root = os.path.join(self.tmp.name, "real_root_f16")
        os.makedirs(real_root, exist_ok=True)
        sym_root = os.path.join(self.tmp.name, "sym_root_f16")
        os.symlink(real_root, sym_root)
        with self.assertRaises(PermissionError):
            fieldnotes._open_real_dirfd_nofollow(sym_root)
        # Real canonical root succeeds and returns a valid dir_fd
        fd = fieldnotes._open_real_dirfd_nofollow(os.path.realpath(real_root))
        os.close(fd)

    def test_v8_f16_symlinked_authorized_root_refused(self):
        # F16 V8: replacing an already-authorized root with a symlink MUST fail closed (never resolved via realpath)
        proj = os.path.join(self.tmp.name, "v8_proj_root")
        outside = os.path.join(self.tmp.name, "v8_outside_target")
        os.makedirs(proj, exist_ok=True)
        os.makedirs(outside, exist_ok=True)
        self.store.x("UPDATE projects SET match=? WHERE id='alpha'", (f'{{"cwd": "{proj}"}}',))
        self.assertEqual(fieldnotes.explicit_project_dirs(self.hub, "alpha"), [os.path.normpath(proj)])
        # Swap authorized root with a symlink pointing outside
        os.rmdir(proj)
        os.symlink(outside, proj)
        self.assertEqual(fieldnotes.explicit_project_dirs(self.hub, "alpha"), [])
        with self.assertRaises(PermissionError):
            fieldnotes._check_path_confined(os.path.join(proj, "ETHNOGRAPHIC_FIELDNOTES.md"), [proj])
        with self.assertRaises(PermissionError):
            fieldnotes.append_fieldnote(os.path.join(proj, "ETHNOGRAPHIC_FIELDNOTES.md"), "must fail", allowed_roots=[proj])
        self.assertFalse(os.path.exists(os.path.join(outside, "ETHNOGRAPHIC_FIELDNOTES.md")))

    def test_auto_capture_emits_hub_event_and_metadata_only_last_capture(self):
        p = os.path.join(self.tmp.name, "AUTO_CONFIRM.md")
        fieldnotes.set_fieldnote_path(self.hub, "alpha", p, actor="owner")
        secret_body = "ethnographic note -- sensitive verbatim framing text that stays out of toast metadata"
        res = fieldnotes.maybe_append_from_owner(self.hub, "alpha", secret_body, agent_id="alpha-lead")
        self.assertIsNotNone(res)
        self.assertEqual(res["entry"], 1)
        self.assertIsNotNone(res["note_id"])

        # Metadata-only last_capture exposed for dashboard confirmation toast (zero note body text!)
        cap = fieldnotes.last_capture(self.store)
        self.assertIsNotNone(cap)
        self.assertEqual(cap["project"], "alpha")
        self.assertEqual(cap["agent"], "alpha-lead")
        self.assertEqual(cap["entry"], 1)
        self.assertEqual(cap["note_id"], res["note_id"])
        self.assertEqual(cap["file"], "AUTO_CONFIRM.md")
        self.assertNotIn("sensitive verbatim", str(cap))
        self.assertEqual(fieldnotes.status(self.hub, "alpha")["last_auto_capture"], cap)
        self.assertIsNone(fieldnotes.last_capture(self.store, project="other"))

        # Hub event recorded on the agent stream
        evs = self.store.events("alpha-lead")
        fn_evs = [e for e in evs if e.get("kind") == "fieldnote"]
        self.assertEqual(len(fn_evs), 1)
        self.assertIn("Entry 1", fn_evs[0]["text"])
        self.assertIn(f"n{res['note_id']}", fn_evs[0]["text"])

        # Idempotent re-scan does not emit a second event
        self.assertIsNone(fieldnotes.maybe_append_from_owner(self.hub, "alpha", secret_body, agent_id="alpha-lead"))
        fn_evs_after = [e for e in self.store.events("alpha-lead") if e.get("kind") == "fieldnote"]
        self.assertEqual(len(fn_evs_after), 1)


if __name__ == "__main__":
    unittest.main()
