"""Unit tests for switchboard/seal.py (Break-Glass Browser / Egress Seal + SHA-256 hash-chained audit log)."""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from switchboard import barrier, seal
from switchboard.store import Store, iso_from_epoch


class SealTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        self.old_wit = os.environ.get("SB_SEAL_WITNESS")
        os.environ["SB_STATE"] = self.tmp.name
        os.environ["SB_SEAL_WITNESS"] = "/nonexistent-witness"
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.hub = SimpleNamespace(s=self.store)

    def tearDown(self):
        self.store.db.close()
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        if self.old_wit is None:
            os.environ.pop("SB_SEAL_WITNESS", None)
        else:
            os.environ["SB_SEAL_WITNESS"] = self.old_wit
        self.tmp.cleanup()

    def test_arm_witness_disarm_clean_receipt(self):
        r = seal.arm(self.store, ttl_minutes=60, note="blind eval window", run_probe=False)
        sid = r["status"]["seal_id"]
        self.assertEqual(r["status"]["state"], "armed")
        self.assertTrue(r["status"]["active"])
        self.assertIn(8802, r["status"]["allowlist"]["ports"])
        self.assertFalse(r["status"]["certifies_zero_unknowns"])

        w1 = seal.witness(self.store, policy_sha256="aaa111", main_pid=4242)
        self.assertFalse(w1["tamper"])
        w2 = seal.witness(self.store, policy_sha256="aaa111", main_pid=4242)
        self.assertFalse(w2["tamper"])

        d = seal.disarm(self.store, reason="eval done", run_probe=False)
        self.assertTrue(d["intact"])
        self.assertEqual(d["status"]["state"], "idle")

        rec = seal.receipt(self.store, sid)
        self.assertTrue(rec["intact"])
        self.assertTrue(rec["released_cleanly"])
        self.assertFalse(rec["broken"])
        self.assertFalse(rec["tamper_detected"])
        self.assertEqual(rec["witness_samples"], 2)
        self.assertFalse(rec["certifies_zero_unknowns"])
        self.assertTrue(rec["chain"]["valid"])

    def test_witness_tamper_and_break_glass_and_ledger_integrity(self):
        r = seal.arm(self.store, ttl_minutes=30, run_probe=False)
        sid = r["status"]["seal_id"]
        seal.witness(self.store, policy_sha256="hashA", main_pid=100)
        t = seal.witness(self.store, policy_sha256="hashB", unsealed_browsers=["brave(pid=999)"])
        self.assertTrue(t["tamper"])
        self.assertEqual(t["event"]["event"], "SEAL_TAMPER_DETECTED")

        b = seal.break_glass(self.store, reason="owner clicked button", source="interstitial", blocked_url="https://example.com")
        self.assertEqual(b["event"]["event"], "SEAL_BROKEN")
        self.assertEqual(b["status"]["state"], "broken")
        self.assertFalse(b["status"]["active"])

        rec = seal.receipt(self.store, sid)
        self.assertTrue(rec["broken"])
        self.assertTrue(rec["tamper_detected"])
        self.assertFalse(rec["intact"])
        self.assertTrue(rec["chain"]["valid"])

        # Direct on-disk tampering breaks SHA-256 chain verification
        p = seal.ledger_path()
        raw = open(p, encoding="utf-8").read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(raw.replace("SEAL_BROKEN", "SEAL_CLEANX", 1))
        ch = seal.verify_chain()
        self.assertFalse(ch["valid"])
        self.assertIn("entry_hash mismatch", ch["error"])

    def test_auto_expire_interstitial_and_barrier(self):
        seal.arm(self.store, ttl_s=120, run_probe=False)
        html_doc = seal.interstitial_html(self.store, "https://example.org/test")
        self.assertIn("#000000", html_doc)
        self.assertIn("#22c55e", html_doc)
        self.assertIn("If you break the seal, we will write it down", html_doc)
        self.assertIn("certifies_zero_unknowns: false", html_doc)

        # Past expiry -> tick auto-expires cleanly
        st = self.store.setting(seal.SETTING_KEY)
        st["expires_at"] = iso_from_epoch(time.time() - 5)
        self.store.set_setting(seal.SETTING_KEY, st)
        self.assertTrue(seal.tick(self.hub))
        self.assertEqual(seal.status(self.store)["state"], "idle")
        self.assertEqual(seal.read_entries()[-1]["event"], "SEAL_AUTO_EXPIRED")

        # Barrier: read-only GET allowed for agents; mutating POST owner/maintainer only
        self.assertTrue(barrier.agent_may("GET", "/api/seal", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/seal/receipt", project="alpha"))
        for ep in ("/api/seal/arm", "/api/seal/break", "/api/seal/disarm", "/api/seal/witness"):
            self.assertFalse(barrier.agent_may("POST", ep, project="alpha"), ep)
            self.assertTrue(barrier.agent_may("POST", ep, project="switchboard"), ep)

    def test_default_allowlist_digest_matches_status_and_concurrent_witness_keeps_exact_count(self):
        armed = seal.arm(self.store, run_probe=False)
        ev = armed["event"]
        st = seal.status(self.store)
        canon_ev = hashlib.sha256(json.dumps(ev["allowlist"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        canon_st = hashlib.sha256(json.dumps(st["allowlist"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(canon_ev, ev["allowlist_sha256"])
        self.assertEqual(canon_st, st["allowlist_sha256"])

        sid = ev["seal_id"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for batch in range(6):
                gate = threading.Barrier(4)

                def obs(src):
                    gate.wait(timeout=5)
                    return seal.witness(self.store, source=src)

                res = [f.result(timeout=10) for f in [pool.submit(obs, f"src-{i}") for i in range(4)]]
                self.assertTrue(all(r["ok"] for r in res))
                expected = 4 * (batch + 1)
                self.assertEqual(seal.status(self.store)["witness_count"], expected)
                self.assertEqual(seal.receipt(self.store, sid)["witness_samples"], expected)


if __name__ == "__main__":
    unittest.main()
