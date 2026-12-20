"""Unit & adversarial self-falsification tests for canonical 6-phase OODPFA (Observe -> Orient -> Decide -> Plan -> Falsify -> Act)."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

from switchboard import airlock, barrier, claims, oofda, oodpfa, queues
from switchboard.store import Store, now


def _make_stopcap_receipt(path, *, decision="SEAL_WITH_AIRLOCK_RESIDUAL_FLAG", capped=True,
                          certifies_zero=False, surface=None, tamper_sha=False):
    body = {
        "schema": "monkey_bound_audit_stopcap_receipt_v1",
        "target": "oodpfa-test-target",
        "decision": decision,
        "monkey_bound_capped": capped,
        "certifies_zero_unknowns": certifies_zero,
        "residual_check_surface": surface if surface is not None else [
            {"id": "R10-MOD-1", "severity": "MOD", "surface": "switchboard/oodpfa.py:verify", "summary": "residual surface check"},
        ],
        "latest_round": {"crit": 0, "real_security_or_math_defect": False, "branding_or_vault_leak": False},
    }
    sha = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    doc = dict(body)
    doc["receipt_sha256"] = ("0" * 64) if tamper_sha else sha
    doc["airlock_envelope_tag"] = "oodpfa-test-tag"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    return path, sha


class TestOodpfaSelfFalsification(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sboodpfa-")
        self.addCleanup(self.tmp.cleanup)
        self.s = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.s.db.close)
        queues.init(self.s)
        oofda.init(self.s)
        oodpfa.init(self.s)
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
        self.plan_path = os.path.join(self.tmp.name, "plan.md")
        with open(self.plan_path, "w", encoding="utf-8") as f:
            f.write("# Plan\n- Kill-gate: abort if S=0 benchmark fails\n")
        with open(self.plan_path, "rb") as f:
            self.plan_sha = hashlib.sha256(f.read()).hexdigest()

    def test_trigger_detection_prefix_token_phrase_and_exclusions(self):
        positives = [
            "OODPFA",
            "oodpfa",
            "OODPFA -- operationalize before launching",
            "oodpfa: lock this plan",
            "[OODPFA] run gate on alpha",
            "slow down and run OODPFA here",
            "observer orient decide plan falasify act",
            "observe orient decide plan falsify act",
            "Observe -> Orient -> Decide -> Plan -> Falsify -> Act",
        ]
        for p in positives:
            self.assertTrue(oodpfa.matches_oodpfa_trigger(p), f"expected OODPFA trigger on {p!r}")

        negatives = [
            "",
            "   ",
            "OOFDA",
            "oofda -- legacy 5-phase",
            "Observe, orient, decide, act",
            "Boyd OODA loop",
            "what is OODPFA?",
            "how does OODPFA work?",
            "explain observe orient decide plan falsify act?",
            "cancel OODPFA",
            "please disable OODPFA now",
            "do not run OODPFA",
            "don't use observe orient decide plan falsify act",
            "/oodpfa status",
            "[from alpha-lead via sb] OODPFA",
            "[CROSS-PROJECT AIRLOCK: alpha -> switchboard] OODPFA",
            "[SB-OODPFA-TRIGGERED] already active OODPFA",
        ]
        for n in negatives:
            self.assertFalse(oodpfa.matches_oodpfa_trigger(n), f"unexpected OODPFA trigger on {n!r}")

    def test_strict_6phase_order_plan_and_falsify_invariants_and_tamper_detection(self):
        # Seed a live running job to prove OODPFA launch gate never touches already-running jobs
        self.s.x(
            "INSERT INTO jobs(id, name, project, agent, host, state, started_at, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-live-1", "existing-run", "alpha", "alpha-lead", "node-1", "running", now(), now()),
        )
        res = oodpfa.trigger(
            self.s, "alpha", agent="alpha-lead", triggered_by="owner",
            source="owner_send", text="OODPFA -- test 6-phase gate",
        )
        cid = res["cycle"]["id"]
        self.assertTrue(cid.startswith("oodpfa-"))
        self.assertTrue(res["cycle"]["last_receipt_id"].startswith("ood-"))
        self.assertEqual(res["cycle"]["phase"], "TRIGGERED")
        self.assertEqual(res["cycle"]["next_phase"], "OBSERVE")
        self.assertTrue(res["cycle"]["launch_blocked"])
        self.assertEqual(res["cycle"]["snapshot"]["live_jobs_count"], 1)

        # Skip-phase attacks from TRIGGERED
        for bad in ("ORIENT", "DECIDE", "PLAN", "FALSIFY", "ACT", "DONE"):
            with self.assertRaises(PermissionError, msg=f"TRIGGERED -> {bad} must fail"):
                oodpfa.advance(self.s, cid, bad, summary="skip attempt", actor="alpha-lead")

        # Launch gate blocked pre-ACT
        with self.assertRaises(PermissionError):
            oodpfa.check_launch_gate(self.s, "alpha", action="sb run")

        # 1. OBSERVE
        r1 = oodpfa.advance(self.s, cid, "OBSERVE", summary="Inspected live jobs and queue", actor="alpha-lead")
        self.assertEqual(r1["cycle"]["phase"], "OBSERVE")
        self.assertTrue(r1["cycle"]["launch_blocked"])
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "DECIDE", summary="skip orient", actor="alpha-lead")

        # 2. ORIENT
        r2 = oodpfa.advance(
            self.s, cid, "ORIENT", summary="Framed hypothesis and constraints",
            evidence={"hypothesis": "H1", "candidate_action": "build grammar"},
            actor="alpha-lead",
        )
        self.assertEqual(r2["cycle"]["phase"], "ORIENT")
        # Out-of-order OOFDA attack: ORIENT -> FALSIFY or ORIENT -> PLAN MUST fail!
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="wrong order",
                evidence={"nogood_check": self.ng_path}, actor="alpha-lead",
            )
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "PLAN", summary="skip decide",
                evidence={"kill_gates": ["abort on fail"]}, actor="alpha-lead",
            )

        # 3. DECIDE (strictly before PLAN and FALSIFY)
        r3 = oodpfa.advance(
            self.s, cid, "DECIDE", summary="Choose shared t==0 grammar over ad-hoc patches",
            evidence={"decision_scope": "grammar_v1", "alternatives": ["keep 4 fragments"]},
            actor="alpha-lead",
        )
        self.assertEqual(r3["cycle"]["phase"], "DECIDE")
        self.assertEqual(r3["cycle"]["next_phase"], "PLAN")
        self.assertTrue(r3["cycle"]["launch_blocked"])

        # Out-of-order attack: DECIDE -> FALSIFY or DECIDE -> ACT MUST fail before PLAN!
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="skip plan",
                evidence={"nogood_check": self.ng_path}, actor="alpha-lead",
            )
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "ACT", summary="skip plan and falsify", actor="alpha-lead")

        # 4. PLAN fail-closed checks: prose-only / missing file / empty file / SHA mismatch MUST fail!
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "PLAN", summary="vague prose plan only", evidence={}, actor="alpha-lead")
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "PLAN", summary="missing file",
                evidence={"plan_files": [os.path.join(self.tmp.name, "does-not-exist.md")]},
                actor="alpha-lead",
            )
        empty_plan = os.path.join(self.tmp.name, "empty.md")
        open(empty_plan, "w", encoding="utf-8").close()
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "PLAN", summary="empty file",
                evidence={"plan_files": [empty_plan]}, actor="alpha-lead",
            )
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "PLAN", summary="bad sha pin",
                evidence={"plan_files": [{"path": self.plan_path, "sha256": "deadbeef0000"}]},
                actor="alpha-lead",
            )

        # Valid PLAN with concrete kill-gate + pinned plan file passes
        r4 = oodpfa.advance(
            self.s, cid, "PLAN", summary="Concrete grammar v1 plan with hard abort gates",
            evidence={
                "kill_gates": ["Abort if parser fails any negative boundary case"],
                "plan_files": [{"path": self.plan_path, "sha256": self.plan_sha[:16]}],
                "steps": ["Define schema", "Run negative suite"],
            },
            actor="alpha-lead",
        )
        self.assertEqual(r4["cycle"]["phase"], "PLAN")
        self.assertTrue(r4["cycle"]["plan_ok"])
        self.assertEqual(r4["cycle"]["plan_receipt_id"], r4["receipt"]["id"])
        self.assertEqual(r4["cycle"]["next_phase"], "FALSIFY")
        self.assertTrue(r4["cycle"]["launch_blocked"])  # still blocked until FALSIFY -> ACT

        # Cannot skip FALSIFY -> ACT or rewind PLAN -> DECIDE
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "ACT", summary="skip falsify", actor="alpha-lead")
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "DECIDE", summary="rewind", actor="alpha-lead")

        # 5. FALSIFY fail-closed checks: prose-only & fake attest MUST fail!
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="looks good to me",
                evidence={}, actor="alpha-lead",
            )
        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "FALSIFY", verdict="SURVIVED", summary="fake attest",
                evidence={"attest_id": "att-deadbeef"}, actor="alpha-lead",
            )

        # Valid mechanical S=0 FALSIFY (verified attest + nogood bank) passes
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-aaaa1111", "alpha-lead", "alpha", now(), "S=0 plan check", 1, 2, 0, "[]"),
        )
        r5 = oodpfa.advance(
            self.s, cid, "FALSIFY", verdict="SURVIVED",
            summary="Plan survived S=0 nogood bank and attest verification",
            evidence={"attest_id": "att-aaaa1111", "nogood_check": self.ng_path},
            actor="alpha-lead",
        )
        self.assertEqual(r5["cycle"]["phase"], "FALSIFY")
        self.assertTrue(r5["cycle"]["falsify_ok"])
        self.assertEqual(r5["cycle"]["falsify_verdict"], "SURVIVED")
        self.assertEqual(r5["receipt"]["evidence"]["plan_receipt_id"], r4["receipt"]["id"])
        self.assertTrue(r5["cycle"]["launch_blocked"])  # still blocked until ACT entered!
        with self.assertRaises(PermissionError):
            oodpfa.check_launch_gate(self.s, "alpha", action="sb queue add")

        # 6. ACT -> unblocks launch gate with linked cycle_id, plan_receipt_id, falsify_receipt_id
        r6 = oodpfa.advance(self.s, cid, "ACT", summary="Executing falsified plan", actor="alpha-lead")
        self.assertEqual(r6["cycle"]["phase"], "ACT")
        self.assertFalse(r6["cycle"]["launch_blocked"])
        gate = oodpfa.check_launch_gate(self.s, "alpha", action="sb run")
        self.assertTrue(gate["allowed"])
        self.assertEqual(gate["cycle_id"], cid)
        self.assertEqual(gate["plan_receipt_id"], r4["receipt"]["id"])
        self.assertEqual(gate["falsify_receipt_id"], r5["receipt"]["id"])

        # Existing live job untouched
        self.assertEqual(self.s.one("SELECT state FROM jobs WHERE id='job-live-1'")["state"], "running")

        # 7. DONE -> closes cleanly, verify_cycle passes all 8 hash-chained receipts
        r7 = oodpfa.advance(self.s, cid, "DONE", summary="Completed cleanly", actor="alpha-lead")
        self.assertEqual(r7["cycle"]["state"], "DONE")
        v = oodpfa.verify_cycle(self.s, cid)
        self.assertTrue(v["valid"], v["errors"])
        self.assertEqual(v["checked_receipts"], 8)
        self.assertTrue(v["plan_ok"])
        self.assertTrue(v["falsify_ok"])

        # Hash-chain tamper detection
        self.s.x("UPDATE oodpfa_receipts SET summary='tampered-plan' WHERE id=?", (r4["receipt"]["id"],))
        vt = oodpfa.verify_cycle(self.s, cid)
        self.assertFalse(vt["valid"])
        self.assertTrue(any("receipt_hash mismatch" in e for e in vt["errors"]))

    def test_falsified_verdict_aborts_and_permanently_blocks_act(self):
        res = oodpfa.trigger(self.s, "alpha", agent="alpha-lead", text="OODPFA")
        cid = res["cycle"]["id"]
        oodpfa.advance(self.s, cid, "OBSERVE", summary="obs")
        oodpfa.advance(self.s, cid, "ORIENT", summary="ori")
        oodpfa.advance(self.s, cid, "DECIDE", summary="dec")
        oodpfa.advance(self.s, cid, "PLAN", summary="plan", evidence={"kill_gates": ["abort on nogood"]})
        r_kill = oodpfa.advance(
            self.s, cid, "FALSIFY", verdict="FALSIFIED",
            summary="Killed by nogood NG-1",
            evidence={"nogood_check": self.ng_path},
            actor="alpha-lead",
        )
        self.assertEqual(r_kill["cycle"]["state"], "ABORTED")
        self.assertFalse(r_kill["cycle"]["falsify_ok"])
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "ACT", summary="try act after abort")
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "DONE", summary="try done after abort")
        self.assertTrue(oodpfa.verify_cycle(self.s, cid)["valid"])

    def test_monkey_bound_stopcap_and_airlock_verification(self):
        sc_bad = os.path.join(self.tmp.name, "bad_sha.json")
        _make_stopcap_receipt(sc_bad, tamper_sha=True)
        sc_good = os.path.join(self.tmp.name, "good_stopcap.json")
        _make_stopcap_receipt(sc_good)

        res = oodpfa.trigger(self.s, "alpha", agent="alpha-lead", text="OODPFA")
        cid = res["cycle"]["id"]
        oodpfa.advance(self.s, cid, "OBSERVE", summary="obs")
        oodpfa.advance(self.s, cid, "ORIENT", summary="ori")
        oodpfa.advance(self.s, cid, "DECIDE", summary="dec")
        oodpfa.advance(self.s, cid, "PLAN", summary="plan", evidence={"plan_file": self.plan_path})

        with self.assertRaises(PermissionError):
            oodpfa.advance(
                self.s, cid, "FALSIFY", verdict="MONKEY_BOUND_CAP", summary="bad sha",
                evidence={"stopcap_receipt": sc_bad},
            )

        rcap = oodpfa.advance(
            self.s, cid, "FALSIFY", verdict="MONKEY_BOUND_CAP",
            summary="Hit Monkey-Bound cap",
            evidence={"stopcap_receipt": sc_good},
            actor="alpha-lead",
        )
        self.assertEqual(rcap["cycle"]["state"], "CAPPED")
        self.assertTrue(rcap["cycle"]["monkey_bound_capped"])
        rid = rcap["receipt"]["id"]

        # Permanently blocks ACT
        with self.assertRaises(PermissionError):
            oodpfa.advance(self.s, cid, "ACT", summary="act after cap")

        # Cross-project Airlock verifies ood-... receipt + Monkey-Bound inspect-first residual line
        meta = airlock.evaluate(
            self.s, "alpha-lead", "sb-lead",
            body=f"Handoff after OODPFA cap ({rid}, {cid})",
        )
        self.assertIn(f"oodpfa={rid}(FALSIFY:MONKEY_BOUND_CAP)", meta["envelope"])
        self.assertIn("monkey_bound_capped=1 residual_surface=1", meta["envelope"])
        self.assertIn("[AIRLOCK-RESIDUAL: inspect first -> R10-MOD-1 switchboard/oodpfa.py:verify]", meta["envelope"])

        # Spoofed/unverified ood-... receipt forces MONKEY_FUZZ / MAX_TIGHT
        spoof = airlock.evaluate(self.s, "alpha-lead", "sb-lead", body="Done with ood-deadbeef")
        self.assertEqual(spoof["bound"], "MAX_TIGHT")
        self.assertEqual(spoof["sender_regime"], "MONKEY_FUZZ")
        self.assertIn("oodpfa_unverified=ood-deadbeef", spoof["envelope"])

    def test_owner_only_override_policy_and_barrier(self):
        # Barrier strictly refuses agents (including switchboard maintainers!) on override & policy
        self.assertFalse(barrier.agent_may("POST", "/api/oodpfa/oodpfa-123/override", project="switchboard"))
        self.assertFalse(barrier.agent_may("POST", "/api/oodpfa/policy", project="switchboard"))
        self.assertFalse(barrier.agent_may("POST", "/api/oodpfa/oodpfa-123/override", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/oodpfa/trigger", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/oodpfa/oodpfa-123/advance", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/oodpfa", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/oodpfa/oodpfa-123", project="alpha"))

        res = oodpfa.trigger(self.s, "alpha", agent="alpha-lead", text="OODPFA")
        cid = res["cycle"]["id"]

        # Agent override & policy change refused in Python too
        with self.assertRaises(PermissionError):
            oodpfa.override_cycle(self.s, cid, "agent bypass", actor="alpha-lead")
        with self.assertRaises(PermissionError):
            oodpfa.override_cycle(self.s, cid, "maintainer bypass", actor="sb-lead")
        with self.assertRaises(PermissionError):
            oodpfa.set_project_policy(self.s, "alpha", require_oodpfa=True, actor="sb-lead")

        # Owner override releases gate with audited receipt
        ov = oodpfa.override_cycle(self.s, cid, "owner emergency release", actor="owner")
        self.assertEqual(ov["cycle"]["state"], "OVERRIDDEN")
        self.assertTrue(oodpfa.verify_cycle(self.s, cid)["valid"])
        self.assertTrue(oodpfa.check_launch_gate(self.s, "alpha")["allowed"])

        # Strict mode blocks launches until an active cycle reaches ACT
        oodpfa.set_project_policy(self.s, "alpha", require_oodpfa=True, actor="owner")
        with self.assertRaises(PermissionError):
            oodpfa.check_launch_gate(self.s, "alpha", action="sb run")
        oodpfa.set_project_policy(self.s, "alpha", require_oodpfa=False, actor="owner")
        self.assertTrue(oodpfa.check_launch_gate(self.s, "alpha")["allowed"])

    def test_transcript_capture_auto_triggers_idempotently(self):
        # Transcript capture auto-triggers idempotently
        tx_path = os.path.join(self.tmp.name, "tx.jsonl")
        with open(tx_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "timestamp": now(),
                "message": {"role": "user", "content": "OODPFA -- pause and plan"},
            }) + "\n")
        cap1 = oodpfa.capture_oodpfa_from_transcript(self.s, "alpha", tx_path, "claude", agent_id="alpha-lead")
        self.assertEqual(len(cap1), 1)
        cap2 = oodpfa.capture_oodpfa_from_transcript(self.s, "alpha", tx_path, "claude", agent_id="alpha-lead")
        self.assertEqual(len(cap2), 0)

    def test_backwards_compatibility_with_existing_oofda_cycles(self):
        # Run a legacy 5-phase OOFDA cycle and a new 6-phase OODPFA cycle side-by-side with zero cross-interference
        oof = oofda.trigger(self.s, "alpha", agent="alpha-lead", text="OOFDA legacy")
        oof_id = oof["cycle"]["id"]
        ood = oodpfa.trigger(self.s, "alpha", agent="alpha-lead", text="OODPFA new")
        ood_id = ood["cycle"]["id"]

        # Advance OOFDA through 5-phase order (FALSIFY before DECIDE)
        oofda.advance(self.s, oof_id, "OBSERVE", summary="obs")
        oofda.advance(self.s, oof_id, "ORIENT", summary="ori")
        oofda.advance(self.s, oof_id, "FALSIFY", verdict="SURVIVED", summary="ok", evidence={"nogood_check": self.ng_path})
        oofda.advance(self.s, oof_id, "DECIDE", summary="dec")
        oofda.advance(self.s, oof_id, "ACT", summary="act")
        self.assertTrue(oofda.check_launch_gate(self.s, "alpha")["allowed"])

        # OODPFA gate MUST still block launches independently until its own 6 phases reach ACT
        with self.assertRaises(PermissionError):
            oodpfa.check_launch_gate(self.s, "alpha", action="sb run")

        # Advance OODPFA through 6-phase order (DECIDE -> PLAN -> FALSIFY -> ACT)
        oodpfa.advance(self.s, ood_id, "OBSERVE", summary="obs")
        oodpfa.advance(self.s, ood_id, "ORIENT", summary="ori")
        oodpfa.advance(self.s, ood_id, "DECIDE", summary="dec")
        oodpfa.advance(self.s, ood_id, "PLAN", summary="plan", evidence={"kill_gates": ["kg1"]})
        oodpfa.advance(self.s, ood_id, "FALSIFY", verdict="SURVIVED", summary="ok", evidence={"nogood_check": self.ng_path})
        oodpfa.advance(self.s, ood_id, "ACT", summary="act")
        self.assertTrue(oodpfa.check_launch_gate(self.s, "alpha")["allowed"])
        self.assertTrue(oofda.verify_cycle(self.s, oof_id)["valid"])
        self.assertTrue(oodpfa.verify_cycle(self.s, ood_id)["valid"])

    def test_cli_sb_oodpfa_help_exposes_all_canonical_subcommands(self):
        sb_bin = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "sb")
        p = subprocess.run([sys.executable, sb_bin, "oodpfa", "--help"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        for subcmd in ("status", "show", "verify", "trigger", "start", "observe", "orient",
                       "decide", "plan", "falsify", "act", "done", "override", "policy"):
            self.assertIn(subcmd, p.stdout, f"missing subcommand {subcmd!r} in sb oodpfa --help")


if __name__ == "__main__":
    unittest.main()
