"""Unit tests for mandatory stack-wide Axiom 0 + Axiomatics + Axiom Coprocessor Gate (no exceptions)."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from switchboard import barrier, chains, coprocessor_axiom, jobs, league, store


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


class _FakeHub:
    def __init__(self, st):
        self.s = st
        self.events = []

    def wake(self):
        pass

    def emit(self, ev, data=None):
        self.events.append((ev, data))


class CoprocessorAxiomTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sb-coproc-axiom-test-")
        self.s = store.Store(os.path.join(self.tmp, "hub.db"))
        ts = store.now()
        for proj in ("core", "unconfigured_blender", "ux"):
            self.s.x("INSERT OR IGNORE INTO projects(id,name,updated_at) VALUES(?,?,?)",
                     (proj, proj, ts))
        self.s.x("INSERT INTO attests(id,agent,project,claim,checks,ok,at) VALUES('att-ax-ok','core-lead','core','verified','[]',1,?)", (ts,))
        self.s.x("INSERT INTO attests(id,agent,project,claim,checks,ok,at) VALUES('att-ax-bad','core-lead','core','failed','[]',0,?)", (ts,))
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,hours,state,exit_code,created_at,finished_at) "
            "VALUES('job-ax-ok','verify-coproc','core','core-lead','devbox','u1','/tmp','[\"/bin/true\"]',2,1024,1.0,'finished',0,?,?)",
            (ts, ts),
        )
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,hours,state,exit_code,created_at,finished_at) "
            "VALUES('job-ax-fail','verify-coproc-fail','core','core-lead','devbox','u2','/tmp','[\"/bin/false\"]',2,1024,1.0,'failed',1,?,?)",
            (ts, ts),
        )
        self.spec_path = os.path.join(self.tmp, "cartographer_axiomatics.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write("# Off-GPU Structural Cartographer Formal Axiomatics\nA0: fail-closed boundary.\n")
        self.art_path = os.path.join(self.tmp, "cartographer.so")
        with open(self.art_path, "wb") as f:
            f.write(b"ELF_MOCK_COPROC_KERNEL_BYTES")

    def tearDown(self):
        self.s.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_proof(self, fname="proof.json", overrides=None):
        obj = {
            "kind": "coprocessor_axiom_proof_v1",
            "coprocessor_id": "off-gpu-cartographer-v1",
            "coprocessor_class": "off_gpu_cartographer",
            "axiom0": {
                "verified": True,
                "fail_closed": True,
                "soft_override": False,
                "irreversible_ruin_blocked": True,
                "blast_radius_bound": "read-only CPU sandbox; zero write authority outside /tmp/carto; two-key gate",
            },
            "axiomatics": {
                "grounded": True,
                "axioms": [
                    {"id": "A0", "statement": "Axiom 0: asymmetry of irreversible ruin — fail-closed boundary, zero unmodeled blast radius"},
                    {"id": "A1", "statement": "Residual-only drafting never mutates verified KV state when toggle is OFF"},
                ],
                "spec_path": self.spec_path,
                "spec_sha256": _sha256(self.spec_path),
            },
            "axiom": {
                "verified": True,
                "verifier": "axiom_checker_v1",
                "violations": 0,
                "sorry_count": 0,
                "failed_axioms": [],
            },
            "no_side_falsifiers": [
                {"id": "NF-1", "description": "non-canonical byte mutation rejected", "deterministic": True, "passed": True},
                {"id": "NF-2", "description": "OOB blast-radius write rejected", "deterministic": True, "passed": True},
            ],
            "toggle_off_parity": {
                "ok": True,
                "default_off": True,
                "toggle_off_diff": 0.0,
            },
            "attest_id": "att-ax-ok",
            "job_id": "job-ax-ok",
            "artifact_sha256s": {self.art_path: _sha256(self.art_path)},
            "passed_hard_gates": True,
            "monotonic_accepted": True,
            "parity_ok": True,
            "metrics": {"objective": 0.012, "finite_ok": True, "toggle_off_diff": 0.0},
        }
        if overrides:
            for k, v in overrides.items():
                if v is None:
                    obj.pop(k, None)
                else:
                    obj[k] = v
        p = os.path.join(self.tmp, fname)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return p

    def test_six_gate_proof_validation_and_every_failure_mode(self):
        # 1. Complete 6/6 proof PASSES
        p_ok = self._write_proof("ok.json")
        res = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_ok)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["checks"]), 6)
        self.assertTrue(all(c["ok"] for c in res["checks"]))

        # 2. Missing / false Axiom 0 FAILS
        p_no_a0 = self._write_proof("no_a0.json", {"axiom0": {"verified": False, "blast_radius_bound": "bounded sandbox"}})
        r_no_a0 = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_no_a0)
        self.assertFalse(r_no_a0["ok"])
        self.assertIn("AXIOM0_GATE_FAIL", ";".join(r_no_a0["reasons"]))

        # 3. Soft override under Axiom 0 FAILS
        p_soft = self._write_proof("soft.json", {"axiom0": {"verified": True, "soft_override": True, "blast_radius_bound": "bounded sandbox"}})
        r_soft = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_soft)
        self.assertFalse(r_soft["ok"])
        self.assertIn("AXIOM0_SOFT_OVERRIDE_FORBIDDEN", ";".join(r_soft["reasons"]))

        # 4. Axiomatics missing Axiom 0 clause or spec SHA mismatch FAILS
        p_bad_spec = self._write_proof("bad_spec.json", {"axiomatics": {
            "grounded": True, "axioms": [{"id": "A1", "statement": "only parity"}],
            "spec_path": self.spec_path, "spec_sha256": "deadbeef" * 8,
        }})
        r_bs = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_bad_spec)
        self.assertFalse(r_bs["ok"])
        self.assertIn("AXIOMATICS_GATE_FAIL", ";".join(r_bs["reasons"]))

        # 5. sorryAx / non-zero violations FAILS
        p_sorry = self._write_proof("sorry.json", {"axiom": {"verified": True, "verifier": "lean_sorryAx", "violations": 0, "sorry_count": 1}})
        r_s = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_sorry)
        self.assertFalse(r_s["ok"])
        self.assertIn("AXIOM_VERIFY_FAIL", ";".join(r_s["reasons"]))

        # 6. Failing deterministic NO-side falsifier FAILS
        p_nf = self._write_proof("bad_nf.json", {"no_side_falsifiers": [{"id": "NF-1", "deterministic": True, "passed": False}]})
        r_nf = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_nf)
        self.assertFalse(r_nf["ok"])
        self.assertIn("NO_SIDE_FALSIFIER_FAIL", ";".join(r_nf["reasons"]))

        # 7. Non-zero Toggle-OFF diff FAILS
        p_top = self._write_proof("bad_top.json", {"toggle_off_parity": {"ok": True, "default_off": True, "toggle_off_diff": 1e-4}})
        r_top = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_top)
        self.assertFalse(r_top["ok"])
        self.assertIn("TOGGLE_OFF_PARITY_FAIL", ";".join(r_top["reasons"]))

        # 8. Failing attest or non-zero job exit FAILS
        p_att = self._write_proof("bad_att.json", {"attest_id": "att-ax-bad", "job_id": "job-ax-fail"})
        r_att = coprocessor_axiom.validate_proof(self.s, "core", proof_path=p_att)
        self.assertFalse(r_att["ok"])
        self.assertIn("VERIFIABLE_RECEIPT_FAIL", ";".join(r_att["reasons"]))

    def test_unconditional_launch_promotion_ingest_publish_drift_and_revocation(self):
        h = _FakeHub(self.s)
        chains.upsert_pool(h, "devbox_cpu", {"host": "devbox", "gpu_required": False, "max_concurrent": 2, "paused": True}, is_owner=True)

        # 1. ZERO EXCEPTIONS even on a project with NO league_loop_config configured!
        with self.assertRaisesRegex(ValueError, "COPROCESSOR_AXIOM0_ACTIVATION_BLOCK"):
            chains.add(h, {
                "pool": "devbox_cpu", "name": "activate-blender-coprocessor",
                "project": "unconfigured_blender", "agent": "b-lead",
                "argv": ["python3", "blender_coprocessor.py", "--activate"],
            })

        # 2. Explicit Axiom 0 bypass flags/env are ALWAYS hard-blocked (even on test scripts!)
        with self.assertRaisesRegex(ValueError, "COPROCESSOR_AXIOM0_BYPASS_FORBIDDEN"):
            chains.add(h, {
                "pool": "devbox_cpu", "name": "test-coproc",
                "project": "core", "agent": "core-lead",
                "argv": ["pytest", "test_coproc.py", "--no-axiom0"],
            })
        with self.assertRaisesRegex(ValueError, "COPROCESSOR_AXIOM0_BYPASS_FORBIDDEN"):
            coprocessor_axiom.enforce_launch_gate(
                self.s, "core", name="normal-run", argv=["/bin/true"], env={"AXIOM0_SKIP": "1"},
            )

        # 3. Normal non-coprocessor jobs & offline coprocessor falsifier tests remain 100% UNBLOCKED
        t_norm = chains.add(h, {
            "pool": "devbox_cpu", "name": "elem5-qwen35-requant",
            "project": "core", "agent": "core-lead",
            "argv": ["python3", "run_quant.py", "--model", "qwen35"],
        })
        self.assertEqual(t_norm["state"], "queued")
        t_test = chains.add(h, {
            "pool": "devbox_cpu", "name": "verify-off-gpu-cartographer-falsifiers",
            "project": "core", "agent": "core-lead",
            "argv": ["python3", "-m", "unittest", "test_off_gpu_cartographer_falsifiers.py"],
        })
        self.assertEqual(t_test["state"], "queued")

        # 4. Unverified coprocessor promotion ([T]/[T:CHAMP]) is HARD BLOCKED even WITHOUT strict_monotonic_promote!
        league.upsert_division(self.s, "unconfigured_blender", {"slug": "collapsed_headless_blender_coprocessor", "metric": "objective", "direction": "min"})
        # Registering [U] in-flight IS allowed
        u_ent = league.upsert_entry(self.s, "unconfigured_blender", {
            "division": "collapsed_headless_blender_coprocessor", "name": "bmesh-v1", "state": "U",
        })
        self.assertEqual(u_ent["belnap"], "U")
        # Promoting to [T:CHAMP] without Axiom 0 proof FAILS CLOSED!
        with self.assertRaisesRegex(ValueError, "COPROCESSOR_AXIOM0_PROMOTION_BLOCK"):
            league.promote_entry(self.s, "unconfigured_blender", u_ent["id"], {
                "champion": True, "immediate": True, "attest_id": "att-ax-ok", "value": 0.01,
            })

        # 5. Host ingest of an unverified coprocessor receipt auto-rejects to [F] + BRINE_HARD!
        league.set_loop_config(self.s, "core", {
            "env_mode": "closed", "strict_monotonic_promote": True, "require_attest_promote": True,
            "publish_allow_public": True, "private_hold_until": "2027-01-07",
        })
        bad_rec = os.path.join(self.tmp, "coproc_no_axiom.json")
        with open(bad_rec, "w", encoding="utf-8") as f:
            json.dump({
                "coprocessor": True, "coprocessor_id": "bolt-coprocessor-v1",
                "passed_hard_gates": True, "monotonic_accepted": True, "parity_ok": True,
                "metrics": {"objective": 0.01, "finite_ok": True, "toggle_off_diff": 0.0},
            }, f)
        ing_fail = league.host_ingest_receipt(self.s, "core", {
            "division": "bolt_coprocessor", "name": "bolt-coprocessor-v1",
            "receipt_path": bad_rec, "job_id": "job-ax-ok", "attest_id": "att-ax-ok",
        }, hub=h)
        self.assertFalse(ing_fail["accepted"])
        self.assertTrue(ing_fail["hard_failure"])
        self.assertIn("COPROCESSOR_AXIOM0_PROMOTION_BLOCK", ";".join(ing_fail["reasons"]))
        self.assertTrue(ing_fail["nogood"]["brine_hard"])

        # 6. publish_check BLOCKS shipping a coprocessor without verified Axiom 0 cert
        repo = os.path.join(self.tmp, "coproc_repo")
        os.makedirs(repo, exist_ok=True)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        pc_blk = league.publish_check(self.s, "core", repo_path=repo, attest_id="att-ax-ok", name="off-gpu-cartographer-v1")
        self.assertFalse(pc_blk["ok"])
        self.assertIn("COPROCESSOR_AXIOM0_PUBLISH_BLOCK", ";".join(pc_blk["reasons"]))

        # 7. Verify & register valid 6/6 proof -> issues immutable axc-... cert -> UNBLOCKS activation, promotion, ingest, and publish!
        p_ok = self._write_proof("carto_valid.json")
        cert = coprocessor_axiom.verify_and_register(self.s, "core", {
            "coprocessor_id": "off-gpu-cartographer-v1",
            "coprocessor_class": "off_gpu_cartographer",
            "proof_path": p_ok, "attest_id": "att-ax-ok", "job_id": "job-ax-ok",
        }, actor="core-lead")
        self.assertTrue(cert["id"].startswith("axc-"))
        self.assertEqual(cert["status"], "verified")

        # Activation chain now SUCCEEDS with verified cert!
        t_act = chains.add(h, {
            "pool": "devbox_cpu", "name": "activate-off-gpu-cartographer-v1",
            "project": "core", "agent": "core-lead", "axiom_cert_id": cert["id"],
            "argv": ["python3", "cartographer.py", "--activate-coprocessor"],
        })
        self.assertEqual(t_act["state"], "queued")

        # Host ingest of verified coprocessor proof SUCCEEDS!
        ing_ok = league.host_ingest_receipt(self.s, "core", {
            "division": "off_gpu_cartographer", "name": "off-gpu-cartographer-v1",
            "receipt_path": p_ok, "job_id": "job-ax-ok", "attest_id": "att-ax-ok",
            "axiom_cert_id": cert["id"],
        }, hub=h)
        self.assertTrue(ing_ok["accepted"], ing_ok)
        self.assertEqual(ing_ok["entry"]["display_state"], "T:CHAMP")

        # publish_check now PASSES with verified cert!
        pc_ok = league.publish_check(
            self.s, "core", repo_path=repo, attest_id="att-ax-ok",
            name="off-gpu-cartographer-v1", axiom_cert_id=cert["id"],
        )
        self.assertTrue(pc_ok["ok"], pc_ok)

        # 8. ANTI-TAMPER DRIFT CHECK: modifying the proof file on disk IMMEDIATELY invalidates the cert and blocks activation!
        with open(p_ok, "a", encoding="utf-8") as f:
            f.write("\n")
        live = coprocessor_axiom.get_cert(self.s, cert["id"], project="core", live_check=True)
        self.assertFalse(live["live_ok"])
        self.assertIn("COPROCESSOR_AXIOM_PROOF_DRIFT", ";".join(live["live_reasons"]))
        with self.assertRaisesRegex(ValueError, "COPROCESSOR_AXIOM0_ACTIVATION_BLOCK"):
            chains.add(h, {
                "pool": "devbox_cpu", "name": "activate-off-gpu-cartographer-v1-tampered",
                "project": "core", "agent": "core-lead", "axiom_cert_id": cert["id"],
                "argv": ["python3", "cartographer.py", "--activate-coprocessor"],
            })

        # 9. Revoking a cert fails closed immediately!
        rev = coprocessor_axiom.revoke_cert(self.s, "core", cert["id"], reason="superseded", actor="core-lead")
        self.assertEqual(rev["status"], "revoked")

    def test_barrier_routes_for_axiom(self):
        for method, path in (
            ("GET", "/api/axiom/status"),
            ("GET", "/api/axiom/schema"),
            ("GET", "/api/axiom/certs/axc-12345678"),
            ("GET", "/api/projects/demo-project/axiom/status"),
            ("GET", "/api/projects/demo-project/axiom/check"),
            ("POST", "/api/projects/demo-project/axiom/verify"),
            ("POST", "/api/projects/demo-project/axiom/check"),
            ("POST", "/api/projects/demo-project/axiom/certs/axc-12345678/revoke"),
        ):
            self.assertTrue(
                any(rx.fullmatch(path) for rx in barrier.AGENT_ROUTES[method]),
                f"{method} {path} missing from AGENT_ROUTES",
            )


if __name__ == "__main__":
    unittest.main()
