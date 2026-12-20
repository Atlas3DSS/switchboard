"""Unit & adversarial falsification tests for deterministic OOFDA (Observe -> Orient -> Falsify -> Decide -> Act)."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest

from switchboard import airlock, barrier, claims, oofda, queues
from switchboard.store import Store, now


def _make_stopcap_receipt(path, *, decision="SEAL_WITH_AIRLOCK_RESIDUAL_FLAG", capped=True,
                          certifies_zero=False, surface=None, tamper_sha=False):
    body = {
        "schema": "monkey_bound_audit_stopcap_receipt_v1",
        "target": "test-target",
        "decision": decision,
        "monkey_bound_capped": capped,
        "certifies_zero_unknowns": certifies_zero,
        "residual_check_surface": surface if surface is not None else [
            {"id": "R15-MOD-1", "severity": "MOD", "surface": "src/guards.py:verify", "summary": "chmod 000 edge"},
        ],
        "latest_round": {"crit": 0, "real_security_or_math_defect": False, "branding_or_vault_leak": False},
    }
    sha = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    doc = dict(body)
    doc["receipt_sha256"] = ("0" * 64) if tamper_sha else sha
    doc["airlock_envelope_tag"] = "test-tag"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    return path, sha


class TestOofdaCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sboofda-")
        self.addCleanup(self.tmp.cleanup)
        self.s = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.s.db.close)
        queues.init(self.s)
        oofda.init(self.s)
        self.s.db.executescript(claims.ATTESTS)
        self.s.x("INSERT INTO projects(id, name, match) VALUES(?,?,?)", ("alpha", "alpha", "{}"))
        self.s.x("INSERT INTO projects(id, name, match) VALUES(?,?,?)", ("switchboard", "switchboard", "{}"))
        self.s.x(
            "INSERT INTO agents(id, project, provider, mode, state, account) VALUES(?,?,?,?,?,?)",
            ("alpha-lead", "alpha", "antigravity", "terminal", "idle", "antigravity-1"),
        )
        self.s.x(
            "INSERT INTO agents(id, project, provider, mode, state, account) VALUES(?,?,?,?,?,?)",
            ("sb-lead", "switchboard", "antigravity", "terminal", "idle", "antigravity-1"),
        )
        self.ng_path = os.path.join(self.tmp.name, "nogoods.json")
        with open(self.ng_path, "w", encoding="utf-8") as f:
            json.dump({"nogoods": [{"id": "NG-1", "reason": "killed"}]}, f)

    def tearDown(self):
        pass

    def test_trigger_detection_deterministic_no_false_positives(self):
        positives = [
            "OOFDA",
            "oofda",
            "OOFDA -- pause and check LFG queue",
            "oofda: slow down",
            "[OOFDA] check #5822",
            "lets slow down, OOFDA",
            "run OOFDA on #6354",
        ]
        for p in positives:
            self.assertTrue(oofda.matches_oofda_trigger(p), f"expected trigger on {p!r}")

        negatives = [
            "",
            "   ",
            "Observe, orient, decide, act",
            "Boyd OODA loop is interesting",
            "what is OOFDA?",
            "how does OOFDA work?",
            "explain OOFDA?",
            "cancel OOFDA",
            "please disable OOFDA now",
            "do not run OOFDA",
            "/oofda status",
            "[from alpha-lead via sb] OOFDA",
            "[CROSS-PROJECT AIRLOCK: alpha -> switchboard] OOFDA",
            "[SB-OOFDA-TRIGGERED] already active OOFDA",
        ]
        for n in negatives:
            self.assertFalse(oofda.matches_oofda_trigger(n), f"unexpected trigger on {n!r}")

    def test_strict_ordering_and_falsify_precedes_decide_and_act(self):
        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", triggered_by="owner", source="owner_send", text="OOFDA")
        cid = res["cycle"]["id"]
        self.assertEqual(res["cycle"]["phase"], "TRIGGERED")
        self.assertEqual(res["cycle"]["next_phase"], "OBSERVE")
        self.assertTrue(res["cycle"]["launch_blocked"])

        # Cannot skip from TRIGGERED to ORIENT/FALSIFY/DECIDE/ACT
        for bad in ("ORIENT", "FALSIFY", "DECIDE", "ACT", "DONE"):
            with self.assertRaises(PermissionError, msg=f"TRIGGERED -> {bad} must fail"):
                oofda.advance(self.s, cid, bad, summary="skip attempt", actor="alpha-lead")

        # Launch gate blocked in TRIGGERED
        with self.assertRaises(PermissionError):
            oofda.check_launch_gate(self.s, "alpha", action="sb run")

        # Advance to OBSERVE
        r1 = oofda.advance(self.s, cid, "OBSERVE", summary="Checked live jobs and queue", actor="alpha-lead")
        self.assertEqual(r1["cycle"]["phase"], "OBSERVE")
        self.assertTrue(r1["cycle"]["launch_blocked"])
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "DECIDE", summary="skip orient+falsify", actor="alpha-lead")

        # Advance to ORIENT
        r2 = oofda.advance(
            self.s, cid, "ORIENT", summary="Candidate: backfill 23 nogoods", actor="alpha-lead",
            evidence={"hypothesis": "23 vaults need nogood pop", "candidate_action": "launch backfill"},
        )
        self.assertEqual(r2["cycle"]["phase"], "ORIENT")
        self.assertTrue(r2["cycle"]["launch_blocked"])

        # HARD CORE INVARIANT: cannot DECIDE or ACT before FALSIFY
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "DECIDE", summary="decide without falsify", actor="alpha-lead")
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "ACT", summary="act without falsify", actor="alpha-lead")

        # Zero prose trust on FALSIFY
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "FALSIFY", verdict="SURVIVED", summary="trust me bro", evidence={}, actor="alpha-lead")

        # Fake attest fails closed
        with self.assertRaises(PermissionError):
            oofda.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="fake attest",
                evidence={"attest_id": "att-deadbeef"}, actor="alpha-lead",
            )

        # Valid nogood-bank check passes FALSIFY
        r3 = oofda.advance(
            self.s, cid, "FALSIFY", verdict="SURVIVED",
            summary="Checked nogood bank; candidate survived S=0 check",
            evidence={"nogood_check": self.ng_path},
            actor="alpha-lead",
        )
        self.assertEqual(r3["cycle"]["phase"], "FALSIFY")
        self.assertTrue(r3["cycle"]["falsify_ok"])
        self.assertEqual(r3["cycle"]["falsify_verdict"], "SURVIVED")
        self.assertTrue(r3["cycle"]["launch_blocked"])  # still blocked until DECIDE -> ACT

        # Cannot skip DECIDE straight to ACT
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "ACT", summary="skip decide", actor="alpha-lead")

        # Cannot step backward to ORIENT
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "ORIENT", summary="rewind", actor="alpha-lead")

        # Advance to DECIDE (still blocked until ACT)
        r4 = oofda.advance(self.s, cid, "DECIDE", summary="Proceed with bounded backfill", actor="alpha-lead")
        self.assertEqual(r4["cycle"]["phase"], "DECIDE")
        with self.assertRaises(PermissionError):
            oofda.check_launch_gate(self.s, "alpha", action="sb queue add")

        # Advance to ACT -> launch gate OPENS with linked cycle_id & falsify_receipt_id
        r5 = oofda.advance(self.s, cid, "ACT", summary="Executing bounded backfill", actor="alpha-lead")
        self.assertEqual(r5["cycle"]["phase"], "ACT")
        self.assertFalse(r5["cycle"]["launch_blocked"])
        gate = oofda.check_launch_gate(self.s, "alpha", action="sb run")
        self.assertTrue(gate["allowed"])
        self.assertEqual(gate["cycle_id"], cid)
        self.assertEqual(gate["falsify_receipt_id"], r3["receipt"]["id"])

        # Close cycle cleanly -> DONE
        r6 = oofda.advance(self.s, cid, "DONE", summary="Backfill finished", actor="alpha-lead")
        self.assertEqual(r6["cycle"]["state"], "DONE")
        v = oofda.verify_cycle(self.s, cid)
        self.assertTrue(v["valid"], v["errors"])
        self.assertEqual(v["checked_receipts"], 7)

        # Tampering with a stored receipt hash breaks verify_cycle
        self.s.x("UPDATE oofda_receipts SET summary='tampered' WHERE id=?", (r3["receipt"]["id"],))
        vt = oofda.verify_cycle(self.s, cid)
        self.assertFalse(vt["valid"])
        self.assertTrue(any("receipt_hash mismatch" in e for e in vt["errors"]))

    def test_falsify_evidence_verifiers_fail_closed(self):
        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA")
        cid = res["cycle"]["id"]
        oofda.advance(self.s, cid, "OBSERVE", summary="obs", actor="alpha-lead")
        oofda.advance(self.s, cid, "ORIENT", summary="ori", actor="alpha-lead")

        # Insert a valid attest and a failed attest + wrong-project attest
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-11112222", "alpha-lead", "alpha", now(), "good claim", 1, 2, 0, "[]"),
        )
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-bad00001", "alpha-lead", "alpha", now(), "failed claim", 0, 1, 1, "[]"),
        )
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-oth00002", "other-agent", "beta", now(), "other proj", 1, 1, 0, "[]"),
        )
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "FALSIFY", verdict="SURVIVED", summary="x", evidence={"attest_id": "att-bad00001"})
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "FALSIFY", verdict="SURVIVED", summary="x", evidence={"attest_id": "att-oth00002"})

        # Bad sha256 pin fails closed
        ev_file = os.path.join(self.tmp.name, "proof.txt")
        with open(ev_file, "w", encoding="utf-8") as f:
            f.write("verified result\n")
        good_sha = hashlib.sha256(b"verified result\n").hexdigest()
        with self.assertRaises(PermissionError):
            oofda.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="bad pin",
                evidence={"files": [{"path": ev_file, "sha256": "deadbeef0000"}]},
            )

        # Valid attest + exact sha256 pin passes
        out = oofda.advance(
            self.s, cid, "FALSIFY", verdict="SURVIVED", summary="verified via attest + pinned file",
            evidence={"attest_id": "att-11112222", "files": [{"path": ev_file, "sha256": good_sha[:16]}]},
            actor="alpha-lead",
        )
        self.assertTrue(out["cycle"]["falsify_ok"])
        self.assertEqual(out["receipt"]["evidence"]["checks_passed"], 2)

    def test_falsified_verdict_aborts_and_permanently_blocks_decide_act(self):
        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA")
        cid = res["cycle"]["id"]
        oofda.advance(self.s, cid, "OBSERVE", summary="obs")
        oofda.advance(self.s, cid, "ORIENT", summary="ori")
        r3 = oofda.advance(
            self.s, cid, "FALSIFY", verdict="FALSIFIED",
            summary="Killed by nogood bank NG-1",
            evidence={"nogood_check": self.ng_path},
            actor="alpha-lead",
        )
        self.assertEqual(r3["cycle"]["state"], "ABORTED")
        self.assertFalse(r3["cycle"]["falsify_ok"])
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "DECIDE", summary="try decide after kill")
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "ACT", summary="try act after kill")
        self.assertTrue(oofda.verify_cycle(self.s, cid)["valid"])

    def test_monkey_bound_stopcap_compatibility_and_airlock_flag(self):
        sc_bad_sha = os.path.join(self.tmp.name, "bad_sha.json")
        _make_stopcap_receipt(sc_bad_sha, tamper_sha=True)
        sc_bad_zero = os.path.join(self.tmp.name, "bad_zero.json")
        _make_stopcap_receipt(sc_bad_zero, certifies_zero=True)
        sc_good = os.path.join(self.tmp.name, "good_stopcap.json")
        _make_stopcap_receipt(sc_good)

        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA")
        cid = res["cycle"]["id"]
        oofda.advance(self.s, cid, "OBSERVE", summary="obs")
        oofda.advance(self.s, cid, "ORIENT", summary="ori")

        # Tampered SHA or certifies_zero_unknowns=True MUST fail closed
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "FALSIFY", verdict="MONKEY_BOUND_CAP", summary="bad sha",
                          evidence={"stopcap_receipt": sc_bad_sha})
        with self.assertRaises(PermissionError):
            oofda.advance(self.s, cid, "FALSIFY", verdict="MONKEY_BOUND_CAP", summary="bad zero",
                          evidence={"stopcap_receipt": sc_bad_zero})

        # Valid stopcap receipt -> CAPPED with structured residual_check_surface
        rcap = oofda.advance(
            self.s, cid, "FALSIFY", verdict="MONKEY_BOUND_CAP",
            summary="Hit 2x esoteric Monkey-Bound cap",
            evidence={"stopcap_receipt": sc_good},
            actor="alpha-lead",
        )
        self.assertEqual(rcap["cycle"]["state"], "CAPPED")
        self.assertTrue(rcap["cycle"]["monkey_bound_capped"])
        self.assertEqual(len(rcap["cycle"]["residual_check_surface"]), 1)
        rid = rcap["receipt"]["id"]

        # Cross-project Airlock surfaces verified OOFDA receipt + Monkey-Bound inspect-first residual line
        meta = airlock.evaluate(
            self.s, "alpha-lead", "sb-lead",
            body=f"Handoff after Monkey-Bound cap ({rid}, {cid})",
        )
        self.assertIn(f"oofda={rid}(FALSIFY:MONKEY_BOUND_CAP)", meta["envelope"])
        self.assertIn("monkey_bound_capped=1 residual_surface=1", meta["envelope"])
        self.assertIn("[AIRLOCK-RESIDUAL: inspect first -> R15-MOD-1 src/guards.py:verify]", meta["envelope"])

        # Spoofed/unverified OOFDA receipt fails closed to MAX_TIGHT
        spoof = airlock.evaluate(self.s, "alpha-lead", "sb-lead", body="Done with oof-deadbeef")
        self.assertEqual(spoof["bound"], "MAX_TIGHT")
        self.assertEqual(spoof["sender_regime"], "MONKEY_FUZZ")
        self.assertIn("oofda_unverified=oof-deadbeef", spoof["envelope"])

    def test_owner_only_override_and_policy_and_barrier(self):
        # Barrier strictly refuses agents (even MAINTAINERS) on override & policy
        self.assertFalse(barrier.agent_may("POST", "/api/oofda/oofda-123/override", project="switchboard"))
        self.assertFalse(barrier.agent_may("POST", "/api/oofda/policy", project="switchboard"))
        self.assertFalse(barrier.agent_may("POST", "/api/oofda/oofda-123/override", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/oofda/trigger", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/oofda/oofda-123/advance", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/oofda", project="alpha"))

        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA")
        cid = res["cycle"]["id"]
        with self.assertRaises(PermissionError):
            oofda.override_cycle(self.s, cid, "agent trying to bypass", actor="alpha-lead")
        with self.assertRaises(PermissionError):
            oofda.set_project_policy(self.s, "alpha", require_oofda=True, actor="alpha-lead")

        # Owner override succeeds and records immutable hash-chained OVERRIDDEN receipt
        ov = oofda.override_cycle(self.s, cid, "false alarm", actor="owner")
        self.assertEqual(ov["cycle"]["state"], "OVERRIDDEN")
        self.assertTrue(oofda.verify_cycle(self.s, cid)["valid"])
        self.assertTrue(oofda.check_launch_gate(self.s, "alpha")["allowed"])

        # Strict project policy blocks launches without active ACT cycle
        oofda.set_project_policy(self.s, "alpha", require_oofda=True, actor="owner")
        with self.assertRaises(PermissionError):
            oofda.check_launch_gate(self.s, "alpha", action="sb run")

    def test_idempotent_trigger_deduplicates_when_already_armed(self):
        r1 = oofda.trigger(self.s, "alpha", agent="alpha-lead", triggered_by="owner", source="owner_send", text="OOFDA -- check queue")
        r2 = oofda.trigger(self.s, "alpha", agent="alpha-lead", triggered_by="owner", source="owner_send", text="OOFDA -- check queue")
        self.assertEqual(r1["cycle"]["id"], r2["cycle"]["id"])

    def test_live_jobs_preserved_when_oofda_triggers(self):
        self.s.x(
            "INSERT INTO jobs(id, name, project, agent, host, argv, state, created_at, started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("job-1217000001-abcdef", "live-run", "alpha", "alpha-lead", "node-1", '["python3","run.py"]',
             "running", now(), now()),
        )
        res = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA")
        self.assertEqual(res["cycle"]["snapshot"]["live_jobs_count"], 1)
        self.assertEqual(res["cycle"]["snapshot"]["live_jobs"][0]["id"], "job-1217000001-abcdef")
        # Live job remains running untouched while new launches are blocked
        j = self.s.one("SELECT state FROM jobs WHERE id=?", ("job-1217000001-abcdef",))
        self.assertEqual(j["state"], "running")
        with self.assertRaises(PermissionError):
            oofda.check_launch_gate(self.s, "alpha", action="sb run")

    def test_transcript_auto_capture_idempotent_and_owner_only(self):
        tpath = os.path.join(self.tmp.name, "transcript.jsonl")
        entries = [
            {"type": "user", "message": {"role": "user", "content": "[from sb-lead via sb] OOFDA"}},
            {"type": "user", "message": {"role": "user", "content": "OOFDA -- pause and check vaults"}},
        ]
        with open(tpath, "w", encoding="utf-8") as f:
            for ent in entries:
                f.write(json.dumps(ent) + "\n")
        c1 = oofda.capture_oofda_from_transcript(self.s, "alpha", tpath, "claude", agent_id="alpha-lead")
        self.assertEqual(len(c1), 1)
        self.assertIn("pause and check vaults", c1[0]["trigger_text"])
        c2 = oofda.capture_oofda_from_transcript(self.s, "alpha", tpath, "claude", agent_id="alpha-lead")
        self.assertEqual(c2, [])


if __name__ == "__main__":
    unittest.main()
