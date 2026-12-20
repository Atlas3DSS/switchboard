"""Unit tests for switchboard/quota.py (per-account quota snapshot, concurrency governor, spill planner, 429 backoff)."""
import os
import tempfile
import unittest
from types import SimpleNamespace

from switchboard import barrier, quota
from switchboard.store import Store, iso_from_epoch


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.hub = SimpleNamespace(s=self.store)
        self.gov = quota.QuotaGovernor()
        self.now_s = 1_765_400_000.0
        self.accts = [
            {"name": "agy-a", "kind": "antigravity", "config_dir": "/tmp/agy-a"},
            {"name": "agy-b", "kind": "antigravity", "config_dir": "/tmp/agy-b"},
            {"name": "agy-c", "kind": "antigravity", "config_dir": "/tmp/agy-c"},
            {"name": "oai", "kind": "codex", "config_dir": "/tmp/oai"},
        ]

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def _usage(self, a_5h=0, a_wk=10, b_5h=20, b_wk=60, c_5h=88, c_wk=70):
        r5 = iso_from_epoch(self.now_s + 3600)
        rw = iso_from_epoch(self.now_s + 86400)
        return {
            "agy-a": {"limits": [{"key": "session", "used": a_5h, "resets": r5}, {"key": "weekly", "used": a_wk, "resets": rw}], "read_at": iso_from_epoch(self.now_s)},
            "agy-b": {"limits": [{"key": "session", "used": b_5h, "resets": r5}, {"key": "weekly", "used": b_wk, "resets": rw}], "read_at": iso_from_epoch(self.now_s)},
            "agy-c": {"limits": [{"key": "session", "used": c_5h, "resets": r5}, {"key": "weekly", "used": c_wk, "resets": rw}], "read_at": iso_from_epoch(self.now_s)},
            "oai": {"limits": [{"key": "weekly", "used": 34, "resets": rw}], "read_at": iso_from_epoch(self.now_s)},
        }

    def test_snapshot_dynamic_caps_and_multi_account_plan(self):
        use = self._usage(a_5h=0, a_wk=10, b_5h=75, b_wk=60, c_5h=88, c_wk=70)
        snap = self.gov.snapshot(self.hub, provider="antigravity", now_s=self.now_s,
                                 usage_override=use, accounts_override=self.accts)
        by_name = {a["name"]: a for a in snap["accounts"]}
        self.assertEqual(by_name["agy-a"]["status"], "READY")
        self.assertEqual(by_name["agy-a"]["max_concurrency"], 4)
        self.assertEqual(by_name["agy-b"]["status"], "THROTTLE")
        self.assertEqual(by_name["agy-b"]["max_concurrency"], 2)
        # Graceful drain-to-zero: 88% 5h tapers to 1 slot instead of hard-cutting at 85%
        self.assertEqual(by_name["agy-c"]["status"], "THROTTLE")
        self.assertEqual(by_name["agy-c"]["max_concurrency"], 1)
        self.assertEqual(snap["recommendation"]["best_account"], "agy-a")
        self.assertEqual(snap["recommendation"]["action"], "SPILL_ACROSS_ACCOUNTS")

        # Weekly 95% (e.g. 5% left) also drains gracefully at 1 slot; only 100% is EXHAUSTED (0 slots)
        use_drain = self._usage(a_5h=0, a_wk=10, b_5h=14, b_wk=95, c_5h=100, c_wk=70)
        snap_d = self.gov.snapshot(self.hub, provider="antigravity", now_s=self.now_s,
                                   usage_override=use_drain, accounts_override=self.accts)
        by_d = {a["name"]: a for a in snap_d["accounts"]}
        self.assertEqual(by_d["agy-b"]["status"], "THROTTLE")
        self.assertEqual(by_d["agy-b"]["max_concurrency"], 1)
        self.assertEqual(by_d["agy-c"]["status"], "EXHAUSTED")
        self.assertEqual(by_d["agy-c"]["max_concurrency"], 0)

        # Planning 10 tasks spills across agy-a (cap 4) and agy-b (cap 1 drain), skipping agy-c (100% exhausted)
        plan = self.gov.plan(self.hub, tasks=10, provider="antigravity", now_s=self.now_s,
                             usage_override=use_drain, accounts_override=self.accts)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["wave_concurrency"], 5)
        self.assertEqual(plan["waves"], 2)
        alloc = {a["account"]: a["assigned_tasks"] for a in plan["allocations"]}
        self.assertEqual(alloc["agy-a"], 8)
        self.assertEqual(alloc["agy-b"], 2)
        self.assertNotIn("agy-c", alloc)
        self.assertEqual([s["account"] for s in plan["skipped_accounts"]], ["agy-c"])

    def test_lease_spill_release_ttl_and_429_backoff(self):
        use = self._usage(a_5h=0, a_wk=10, b_5h=10, b_wk=40, c_5h=100, c_wk=50)
        # Request 4 leases with max_per_account=2 -> spreads 2 on agy-a and 2 on agy-b (never touches exhausted agy-c)
        l1 = self.gov.lease(self.hub, provider="antigravity", count=4, max_per_account=2, ttl_s=120,
                            holder="wf-1", now_s=self.now_s, usage_override=use, accounts_override=self.accts)
        self.assertTrue(l1["ok"])
        self.assertEqual(l1["granted_count"], 4)
        counts = {}
        for x in l1["leases"]:
            counts[x["account"]] = counts.get(x["account"], 0) + 1
        self.assertEqual(counts, {"agy-a": 2, "agy-b": 2})

        # 5th concurrent request hits WAIT_SLOTS (governor prevents bursting into 429)
        l_full = self.gov.lease(self.hub, provider="antigravity", count=1, max_per_account=2,
                                now_s=self.now_s, usage_override=use, accounts_override=self.accts)
        self.assertFalse(l_full["ok"])
        self.assertEqual(l_full["action"], "WAIT_SLOTS")

        # Report 429 on agy-a -> trips cooldown, frees its failed lease, spills next lease to agy-b once freed
        a_lease = next(x["lease_id"] for x in l1["leases"] if x["account"] == "agy-a")
        b_lease = next(x["lease_id"] for x in l1["leases"] if x["account"] == "agy-b")
        rep = self.gov.report_429(self.hub, account="agy-a", lease_id=a_lease, retry_after_s=300,
                                  now_s=self.now_s, usage_override=use, accounts_override=self.accts)
        self.assertEqual(rep["backoff_seconds"], 300)
        self.gov.release(b_lease)
        l2 = self.gov.lease(self.hub, provider="antigravity", count=1, max_per_account=2,
                            now_s=self.now_s + 1, usage_override=use, accounts_override=self.accts)
        self.assertTrue(l2["ok"])
        self.assertEqual(l2["leases"][0]["account"], "agy-b")

        # Report 429 on agy-b too -> ALL accounts exhausted/backed-off/paused -> PAUSE_AND_CHECKPOINT with backoff_seconds
        self.gov.report_429(self.hub, account="agy-b", retry_after_s=120, now_s=self.now_s + 2,
                            usage_override=use, accounts_override=self.accts)
        l_stop = self.gov.lease(self.hub, provider="antigravity", count=1, max_per_account=2,
                                now_s=self.now_s + 3, usage_override=use, accounts_override=self.accts)
        self.assertFalse(l_stop["ok"])
        self.assertEqual(l_stop["action"], "PAUSE_AND_CHECKPOINT")
        self.assertGreater(l_stop["backoff_seconds"], 0)
        self.assertIn("Checkpoint", l_stop["guidance"])

        # After backoff + TTL expiry -> slots auto-reap and account recovers cleanly
        l_rec = self.gov.lease(self.hub, provider="antigravity", count=1, max_per_account=2,
                               now_s=self.now_s + 400, usage_override=use, accounts_override=self.accts)
        self.assertTrue(l_rec["ok"])
        self.assertEqual(l_rec["leases"][0]["account"], "agy-a")

    def test_barrier_routes_open_for_agents(self):
        # Barrier routes open for agents
        for method, path in [
            ("GET", "/api/quota"),
            ("GET", "/api/accounts"),
            ("POST", "/api/quota/plan"),
            ("POST", "/api/quota/lease"),
            ("POST", "/api/quota/release"),
            ("POST", "/api/quota/report-429"),
        ]:
            self.assertTrue(barrier.agent_may(method, path, project="alpha"), f"missing {method} {path}")

    def test_bottleneck_headroom_beats_low_weekly_and_supports_multi_provider_pools(self):
        # Exact scenario from owner directive:
        # agy-a: 5h=1% (99% left), wk=12% (88% left) -> bottleneck=88%
        # agy-b: 5h=3% (97% left), wk=76% (24% left) -> bottleneck=24%
        # agy-c: 5h=0% (100% left), wk=68% (32% left) -> bottleneck=32%
        # oai (codex): wk=34% (66% left) -> bottleneck=66%
        use = self._usage(a_5h=1, a_wk=12, b_5h=3, b_wk=76, c_5h=0, c_wk=68)
        snap = self.gov.snapshot(self.hub, providers="antigravity,codex", now_s=self.now_s,
                                 usage_override=use, accounts_override=self.accts)
        self.assertEqual(snap["recommendation"]["best_account"], "agy-a")
        self.assertEqual(snap["recommendation"]["best_provider"], "antigravity")
        by_name = {a["name"]: a for a in snap["accounts"]}
        self.assertEqual(by_name["agy-a"]["bottleneck_left_pct"], 88)
        self.assertEqual(by_name["oai"]["bottleneck_left_pct"], 66)
        self.assertEqual(by_name["agy-c"]["bottleneck_left_pct"], 32)
        self.assertEqual(by_name["agy-b"]["bottleneck_left_pct"], 24)

        # Leasing 2 slots across multi-provider pool picks agy-a (88%) then oai (66%)!
        lres = self.gov.lease(self.hub, providers="antigravity,codex", count=2, max_per_account=2,
                              now_s=self.now_s, usage_override=use, accounts_override=self.accts)
        self.assertEqual([(x["account"], x["provider"]) for x in lres["leases"]],
                         [("agy-a", "antigravity"), ("oai", "codex")])

    def test_report_429_without_retry_after_does_not_shorten_existing_longer_cooldown(self):
        use = self._usage(a_5h=20, a_wk=15)
        accts = [{"name": "oai", "kind": "codex", "config_dir": "/tmp/oai"}]
        batch = self.gov.lease(self.hub, provider="codex", count=2, now_s=self.now_s,
                               usage_override=use, accounts_override=accts)
        self.assertEqual(batch["granted_count"], 2)
        l1, l2 = batch["leases"]
        r1 = self.gov.report_429(self.hub, account="oai", lease_id=l1["lease_id"],
                                 retry_after_s=3600, now_s=self.now_s + 1,
                                 usage_override=use, accounts_override=accts)
        self.assertEqual(r1["backoff_seconds"], 3600)
        r2 = self.gov.report_429(self.hub, account="oai", lease_id=l2["lease_id"],
                                 now_s=self.now_s + 2,
                                 usage_override=use, accounts_override=accts)
        self.assertGreaterEqual(r2["backoff_seconds"], 3599)
        still_blocked = self.gov.lease(self.hub, provider="codex", count=1, now_s=self.now_s + 600,
                                       usage_override=use, accounts_override=accts)
        self.assertFalse(still_blocked["ok"])


if __name__ == "__main__":
    unittest.main()
