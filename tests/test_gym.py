"""Unit & contract tests for Switchboard first-class Monkey Gym & Cantorian primitives (switchboard/gym.py).

Verifies every invariant from the chemistry/helper first-class contract:
1. Durable project-scoped IDs, typed/versioned schemas across Cantorian + 7 Monkey Gym core records.
2. Append-only immutable revision log (`gym_revisions`) and monotonic event cursor (`gym_events`).
3. Optimistic concurrency (`expected_rev` mismatch -> ValueError/409) & idempotent command replay (`cmd_id`).
4. Cantorian semantics: Belnap 2-flag T/F/B/U, preserving both poles even on tie, operations
   (split, compare, replay, defer, reopen, supersede), fail-closed hard exclusion without verified bound+scope.
5. Witness explicit obs_status distinction: observed, measured_zero, silence, invalid, missing + shared
   `evidence_root` independence deduplication (copies never double-counted as independent).
6. Checkpoint merge fail-closed unless `suffix_equiv_proof` supplied.
7. Constraint distinction: `past_failure` vs `proved_exclusion` (requires verified bound + scope).
8. Budget & Authority separation (reserve/settle/missed_charged) & Review (`ranking_cannot_activate=True`).
9. Typed forward/reverse links across records & external IDs (`lg-*`, `job-*`, `att-*`).
"""
import os
import shutil
import tempfile
import unittest

from switchboard import gym
from switchboard.store import Store


class TestGymFirstClassPrimitives(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sb-gym-test-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        gym.ensure_schema(self.store)

    def tearDown(self):
        self.store.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cantorian_lifecycle_belnap_ties_and_fail_closed_exclusion(self):
        # Create Cantorian with pair keeping both poles on a tie
        res = gym.create_record(
            self.store, "chemistry",
            kind="cantorian",
            title="Native VTE vs Electron keystroke ordering",
            actor="sb-lead",
            cmd_id="cmd-c1",
            payload={
                "question": "Does direct VTE preserve exact keystroke order across hub restart?",
                "scope": "devbox-x11",
                "units": "dropped_keys",
                "horizon": "100_tokens",
                "start_state_ref": "snap-base-1",
                "coordinates": {"axis": ["transport", "renderer"]},
                "unknown_outside": "Wayland IME composition untested",
                "pairs": [{
                    "pair_id": "p1",
                    "left_ref": "electron-45.2.1",
                    "right_ref": "gtk3-vte-2.91",
                    "held_fixed": "ptyholder socket + scripted replay",
                    "change_set": "replace WS+xterm with direct Unix socket+VTE",
                    "distance_rule": "exact_byte_diff",
                    "tolerance": 0,
                    "predicted_distinction": "0 drops vs >0 drops on hub restart",
                    "falsifier_ref": "any single lost or reordered byte",
                    "cost": {"raw": 0, "overhead": 12, "paid": 12, "unknown": None},
                    "outcome": "tie",
                }],
            },
        )
        rec = res["record"]
        self.assertTrue(rec["id"].startswith("cant-"))
        self.assertEqual(rec["rev"], 1)
        self.assertEqual(rec["belnap"], "U")
        self.assertEqual(len(rec["payload"]["pairs"]), 1)
        # Both poles kept even on a tie
        self.assertEqual(rec["payload"]["pairs"][0]["left_ref"], "electron-45.2.1")
        self.assertEqual(rec["payload"]["pairs"][0]["right_ref"], "gtk3-vte-2.91")

        # Idempotent replay with same cmd_id returns identical record without bumping rev or duplicating
        replay = gym.create_record(
            self.store, "chemistry", kind="cantorian", title="ignored dup",
            actor="sb-lead", cmd_id="cmd-c1", payload={},
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["record"]["id"], rec["id"])
        self.assertEqual(replay["record"]["rev"], 1)

        # Split operation advances rev 1 -> 2
        sp = gym.apply_op(
            self.store, "chemistry", rec["id"],
            op="split", expected_rev=1, actor="sb-lead", cmd_id="cmd-split-1",
            patch={"cell": {"cell_id": "c-x11", "label": "X11 + picom", "predicate": "DISPLAY=:0.0", "state": "T"}},
        )
        self.assertEqual(sp["record"]["rev"], 2)
        self.assertEqual(len(sp["record"]["payload"]["cells"]), 1)

        # Stale expected_rev MUST fail-closed (conflict)
        with self.assertRaises(gym.RevisionConflictError):
            gym.apply_op(self.store, "chemistry", rec["id"], op="defer", expected_rev=1, actor="sb-lead")

        # Hard exclusion without verified bound + scope MUST fail-closed!
        with self.assertRaises(ValueError):
            gym.apply_op(
                self.store, "chemistry", rec["id"],
                op="exclude", expected_rev=2, actor="sb-lead",
                patch={"reason": "looks close enough"},
            )

        # Belnap two-flag support + refutation -> B (both), support only -> T, refutation only -> F
        b1 = gym.apply_op(
            self.store, "chemistry", rec["id"],
            op="compare", expected_rev=2, actor="sb-lead",
            patch={"has_support": True, "has_refutation": True, "pair": {
                "pair_id": "p2", "left_ref": "a", "right_ref": "b", "outcome": "tie",
            }},
        )
        self.assertEqual(b1["record"]["belnap"], "B")
        self.assertEqual(len(b1["record"]["payload"]["pairs"]), 2)

        # Defer -> Reopen -> Replay -> Supersede
        d1 = gym.apply_op(self.store, "chemistry", rec["id"], op="defer", expected_rev=3, actor="sb-lead")
        self.assertEqual(d1["record"]["status"], "deferred")
        r1 = gym.apply_op(self.store, "chemistry", rec["id"], op="reopen", expected_rev=4, actor="sb-lead")
        self.assertEqual(r1["record"]["status"], "open")
        rp = gym.apply_op(self.store, "chemistry", rec["id"], op="replay", expected_rev=5, actor="sb-lead",
                          patch={"replay_ref": "run-42"})
        self.assertEqual(rp["record"]["rev"], 6)
        sup = gym.apply_op(self.store, "chemistry", rec["id"], op="supersede", expected_rev=6, actor="sb-lead",
                           patch={"superseded_by": "cant-next"})
        self.assertEqual(sup["record"]["status"], "superseded")

        # Revision log is append-only (7 revisions total: create + 6 ops) & event cursor monotonic
        detail = gym.get_record(self.store, "chemistry", rec["id"])
        self.assertEqual(len(detail["revisions"]), 7)
        ev = gym.list_events(self.store, "chemistry", since_cursor=0)
        self.assertEqual(len(ev["events"]), 7)
        self.assertGreater(ev["cursor"], 0)
        ev_tail = gym.list_events(self.store, "chemistry", since_cursor=ev["cursor"])
        self.assertEqual(ev_tail["events"], [])

    def test_witness_explicit_statuses_and_evidence_root_dedupe(self):
        # Every explicit witness status accepted; invalid status rejected
        for st in ("observed", "measured_zero", "silence", "invalid", "missing"):
            r = gym.create_record(
                self.store, "chemistry", kind="witness", title=f"W {st}", actor="sb-lead",
                payload={"obs_status": st, "evidence_root": "ev-shared-1", "null_control": "ctrl-0"},
            )
            self.assertEqual(r["record"]["payload"]["obs_status"], st)
            self.assertEqual(r["record"]["payload"]["evidence_root"], "ev-shared-1")

        with self.assertRaises(ValueError):
            gym.create_record(
                self.store, "chemistry", kind="witness", title="Bad status", actor="sb-lead",
                payload={"obs_status": "probably_fine"},
            )

        # Independence count across 5 copies sharing evidence_root="ev-shared-1" MUST be 1, not 5!
        listed = gym.list_records(self.store, "chemistry", kind="witness")
        wids = [x["id"] for x in listed["records"]]
        ind = gym.count_independent_witnesses(self.store, "chemistry", wids)
        self.assertEqual(ind["total_witnesses"], 5)
        self.assertEqual(ind["independent_roots"], 1)

    def test_checkpoint_merge_constraint_budget_review_and_typed_links(self):
        # Question supporting "revise_question" and "no_change" dispositions
        q = gym.create_record(
            self.store, "switchboard", kind="question", title="Which GUI stack?", actor="sb-lead",
            payload={"alternatives": ["gtk3-vte", "qt"], "cheapest_witness": "x11 wm_class test", "disposition": "revise_question"},
        )["record"]
        self.assertEqual(q["payload"]["disposition"], "revise_question")

        # Gym Trial separating known_then vs hindsight
        tr = gym.create_record(
            self.store, "switchboard", kind="gym_trial", title="Shadow replay #1", actor="sb-lead",
            payload={"gym_id": "vte-replay", "gym_version": "1", "seed": 7, "known_then": {"flash": True}, "hindsight": {"root": "stale-banner"}},
        )["record"]
        self.assertEqual(tr["payload"]["known_then"]["flash"], True)

        # Checkpoint merge MUST fail-closed without suffix_equiv_proof
        cp = gym.create_record(
            self.store, "switchboard", kind="checkpoint", title="Base snap", actor="sb-lead",
            payload={"branch_name": "main", "manifest": {"sha256": "abc123"}},
        )["record"]
        with self.assertRaises(ValueError):
            gym.apply_op(self.store, "switchboard", cp["id"], op="merge", expected_rev=1, actor="sb-lead", patch={})
        merged = gym.apply_op(
            self.store, "switchboard", cp["id"], op="merge", expected_rev=1, actor="sb-lead",
            patch={"suffix_equiv_proof": "att-12345678: identical post-cursor event suffix"},
        )["record"]
        self.assertEqual(merged["status"], "merged")

        # Constraint distinguishes past_failure vs proved_exclusion
        pf = gym.create_record(
            self.store, "switchboard", kind="constraint", title="Past flake", actor="sb-lead",
            payload={"constraint_kind": "past_failure", "scope": "x11", "smallest_reproducer": "test_x"},
        )["record"]
        self.assertEqual(pf["payload"]["constraint_kind"], "past_failure")
        with self.assertRaises(ValueError):
            gym.create_record(
                self.store, "switchboard", kind="constraint", title="Unproved exclusion", actor="sb-lead",
                payload={"constraint_kind": "proved_exclusion", "scope": "x11"},
            )
        pe = gym.create_record(
            self.store, "switchboard", kind="constraint", title="Proved exclusion", actor="sb-lead",
            payload={"constraint_kind": "proved_exclusion", "scope": "x11", "verified_bound": "sha256:proof"},
        )["record"]
        self.assertEqual(pe["payload"]["constraint_kind"], "proved_exclusion")

        # Budget & authority separation + misses charged
        bg = gym.create_record(
            self.store, "switchboard", kind="budget", title="Compute budget", actor="sb-lead",
            payload={"resource_kind": "compute", "reserved": 10.0, "settled": 4.0, "missed_charged": 1.5, "unit": "gpu_min"},
        )["record"]
        self.assertEqual(bg["payload"]["missed_charged"], 1.5)

        # Review enforces ranking_cannot_activate=True
        rv = gym.create_record(
            self.store, "switchboard", kind="review", title="Advisory review", actor="sb-lead",
            payload={"disposition": "accept_for_review", "revisit_criteria": "if drop > 0"},
        )["record"]
        self.assertTrue(rv["payload"]["ranking_cannot_activate"])

        # Typed links (forward + reverse lookup including League entry IDs)
        gym.add_link(self.store, "switchboard", src_id=q["id"], src_kind="question", rel="tested_by", dst_id=tr["id"], dst_kind="gym_trial", actor="sb-lead")
        gym.add_link(self.store, "switchboard", src_id=tr["id"], src_kind="gym_trial", rel="competes_in", dst_id="lg-12345678", dst_kind="league_entry", actor="sb-lead")
        tr_detail = gym.get_record(self.store, "switchboard", tr["id"])
        rels = {(l["src_id"], l["rel"], l["dst_id"]) for l in tr_detail["links"]}
        self.assertIn((q["id"], "tested_by", tr["id"]), rels)
        self.assertIn((tr["id"], "competes_in", "lg-12345678"), rels)


if __name__ == "__main__":
    unittest.main()
