"""Antigravity usage credits polling, burn-rate ledger, turn correlation, USD math, and exhaustion exemption."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SB_STATE"] = tempfile.mkdtemp(prefix="sbcred-")

from switchboard import accounts, antigravity, autopilot, credits, discovery, exhausted  # noqa: E402
from switchboard.store import Store, iso_from_epoch  # noqa: E402


class CreditsUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbcred-case-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        credits._cache.clear()
        credits._log_cache.clear()

    def test_parse_formats(self):
        self.assertEqual(credits.parse("Remaining credits\t2500\n"), 2500)
        self.assertEqual(credits.parse("Remaining credits\t0\n"), 0)
        self.assertEqual(credits.parse("Model credits\nRemaining credits  12,345\n"), 12345)
        self.assertIsNone(credits.parse("Authentication required"))
        self.assertIsNone(credits.parse(""))

    def test_record_spend_topup_correlation_and_usd_math(self):
        self.store.upsert_project({"id": "flare", "name": "Flare"})
        self.store.add_agent({
            "id": "arganought", "project": "flare", "title": "Arganought",
            "provider": "antigravity", "account": "antigravity-a",
            "model": "gemini-4-carbon-high", "mode": "terminal", "session_id": "sid-1",
        })
        t0 = 1_796_000_000.0
        tx = os.path.join(self.tmp, "transcript.jsonl")
        with open(tx, "w", encoding="utf-8") as f:
            for i in range(4):
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": iso_from_epoch(t0 + 60 + i * 30),
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 5000,
                    "output_tokens": 500,
                    "cache_read_tokens": 80000,
                }) + "\n")
        os.utime(tx, (t0 + 180, t0 + 180))

        with mock.patch.object(discovery, "transcript_path", return_value=tx):
            # Baseline at 2500
            credits.record_sample("antigravity-a", 2500, now_s=t0, store=self.store, state_dir=self.tmp)
            # Spend 50 credits over 30 minutes (0.5h) across 4 turns (22,000 non-cache tokens)
            st = credits.record_sample("antigravity-a", 2450, now_s=t0 + 1800, store=self.store, state_dir=self.tmp)
            self.assertEqual(st["changed_at"], t0 + 1800)
            # Top-up of +1000 must NOT count as negative spend
            credits.record_sample("antigravity-a", 3450, now_s=t0 + 2000, store=self.store, state_dir=self.tmp)

        s = credits.summary(
            "antigravity-a", 3450, t0 + 2000, changed_at_epoch=t0 + 2000,
            now_s=t0 + 2000, usd_per_1k=10.0, include_recent=True, state_dir=self.tmp,
        )
        self.assertEqual(s["remaining"], 3450)
        self.assertEqual(s["spent_1h"], 50)
        self.assertEqual(s["spent_24h"], 50)
        self.assertEqual(s["spent_total"], 50)
        self.assertEqual(s["topup_total"], 1000)
        self.assertEqual(s["turns_24h"], 4)
        self.assertEqual(s["noncache_tokens_24h"], 22000)
        self.assertAlmostEqual(s["credits_per_turn_24h"], 12.5, places=2)
        self.assertGreater(s["rate_per_h"], 0)
        self.assertIsNotNone(s["runway_h"])
        # $10 per 1,000 credits -> 3450 left = $34.50, 50 spent = $0.50, 12.5/turn = $0.125/turn
        self.assertAlmostEqual(s["usd_remaining"], 34.50, places=2)
        self.assertAlmostEqual(s["usd_spent_24h"], 0.50, places=2)
        self.assertAlmostEqual(s["usd_per_turn_24h"], 0.125, places=3)
        self.assertEqual(len(s["recent"]), 2)
        self.assertEqual(s["recent"][0]["kind"], "topup")
        self.assertEqual(s["recent"][1]["kind"], "spend")
        self.assertEqual(s["recent"][1]["agents"][0]["agent"], "arganought")

    def test_exhausted_allows_antigravity_account_with_credits_unless_credit_guard_blocks(self):
        now_s = time.time()
        future = iso_from_epoch(now_s + 3600)
        read_at = iso_from_epoch(now_s)
        accts = [
            {"name": "antigravity-a", "kind": "antigravity"},
            {"name": "antigravity-b", "kind": "antigravity"},
        ]
        use = {
            "antigravity-a": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}],
                "credits": {"remaining": 2500, "read_at": read_at, "read_at_epoch": now_s},
            },
            "antigravity-b": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}],
                "credits": {"remaining": 0, "read_at": read_at, "read_at_epoch": now_s},
            },
        }
        ag_cred = {"id": "arganought", "project": "flare", "provider": "antigravity",
                   "account": "antigravity-a", "model": "gemini-4-carbon-high", "use_credits": True}
        ag_off = {"id": "worker-b", "project": "demo", "provider": "antigravity",
                  "account": "antigravity-a", "model": "gemini-4-neon-xhigh", "use_credits": False}
        ag_zero = {"id": "worker-c", "project": "demo", "provider": "antigravity",
                   "account": "antigravity-b", "model": "gemini-4-neon-high", "use_credits": True}
        with mock.patch.object(discovery, "accounts", return_value=accts):
            # Weekly is 100%, use_credits=True AND Remaining credits = 2500 -> NOT out_of_tokens!
            self.assertIsNone(exhausted.account_exhaustion(self.store, ag_cred, use=use, now=now_s))
            # Weekly is 100%, use_credits=False even though 2500 credits exist -> STILL out_of_tokens (button is off)!
            ex_off = exhausted.account_exhaustion(self.store, ag_off, use=use, now=now_s)
            self.assertIsNotNone(ex_off)
            self.assertIn("extra usage off", ex_off["reason"])
            # Remaining credits = 0 even with use_credits=True -> STILL out_of_tokens!
            ex0 = exhausted.account_exhaustion(self.store, ag_zero, use=use, now=now_s)
            self.assertIsNotNone(ex0)
            self.assertEqual(ex0["kind"], "out_of_tokens")

            # If Credit Guard is engaged, non-allowlisted agent IS still blocked even with use_credits=True + credits > 0
            self.store.set_setting(autopilot.CREDIT_GUARD_KEY, {"active": True})
            ex_cg = exhausted.account_exhaustion(self.store, ag_cred, use=use, now=now_s)
            self.assertIsNotNone(ex_cg)
            self.assertEqual(ex_cg["source"], "credit_guard")

    def test_accounts_usage_attaches_credits_and_recovers_older_429(self):
        now_s = time.time()
        hit = {"at": now_s - 120, "resets": now_s + 7200}
        acct = [{"name": "antigravity-a", "kind": "antigravity", "config_dir": self.tmp}]
        empty_usage = "Gemini Models\tWeekly Limit Remaining\t0%\t2026-12-04T09:31:39Z\n"
        subs = antigravity.parse_usage(empty_usage)
        cred_val = {"remaining": 2500, "read_at": iso_from_epoch(now_s), "read_at_epoch": now_s}
        with mock.patch.object(accounts.discovery, "accounts", return_value=acct), \
                mock.patch.object(antigravity, "quota_hit", return_value=hit), \
                mock.patch.object(antigravity, "subscription_usage", return_value=(subs, now_s)), \
                mock.patch.object(credits, "reading", return_value=cred_val):
            u = accounts.usage()["antigravity-a"]
            self.assertEqual(u["credits"]["remaining"], 2500)
            # Older 429 before credits were confirmed > 0 is superseded (no active quota 100% block)
            self.assertNotIn("quota", [l["key"] for l in u["limits"]])

    def test_stale_screen_quota_superseded_by_newer_credits_but_fresh_screen_quota_still_blocks(self):
        now_s = time.time()
        future = iso_from_epoch(now_s + 3600)
        read_at = iso_from_epoch(now_s)
        use = {
            "antigravity-a": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}],
                "credits": {"remaining": 2500, "read_at": read_at, "read_at_epoch": now_s},
            },
        }
        screen = "> hi\n\n⚠ Individual quota reached. Resets in 100h.\n\n>\n"

        class _Term:
            def __init__(self, out_t):
                self.alive, self.last_output, self.state = True, out_t, {"started_at": now_s - 600}
            def view(self): return True, False, ""
            def text(self): return screen

        class _Terms:
            def __init__(self, t): self._t, self.switching = t, {}
            def term(self, aid): return self._t

        class _Hub:
            def __init__(self, s, t): self.s, self.t = s, _Terms(t)

        ag = {"id": "worker-c", "project": "demo", "provider": "antigravity",
              "account": "antigravity-a", "model": "gemini-4-neon-high", "use_credits": True}
        accts = [{"name": "antigravity-a", "kind": "antigravity"}]
        with mock.patch.object(discovery, "accounts", return_value=accts):
            # Older screen error (before credits reading) -> superseded by remaining=2500 when use_credits=True
            self.assertIsNone(exhausted.status(_Hub(self.store, _Term(now_s - 30)), ag, use=use, now=now_s))
            # Newer screen error (AFTER credits reading) -> still blocks!
            ex = exhausted.status(_Hub(self.store, _Term(now_s + 5)), ag, use=use, now=now_s + 10)
            self.assertIsNotNone(ex)
            self.assertEqual(ex["source"], "screen_quota")

    def test_per_agent_use_credits_toggle_and_launch_argv(self):
        from switchboard import barrier, handoff, hub as hubmod, terminals
        now_s = time.time()
        future = iso_from_epoch(now_s + 3600)
        past = iso_from_epoch(now_s - 60)
        read_at = iso_from_epoch(now_s)
        h = hubmod.Hub(self.store)
        self.store.upsert_project({"id": "demo", "name": "Demo"})
        self.store.add_agent({
            "id": "ink", "project": "demo", "title": "Ink", "provider": "antigravity",
            "account": "antigravity-a", "model": "gemini-4-neon-high",
            "mode": "terminal", "cwd": self.tmp,
        })
        self.store.add_agent({
            "id": "cl", "project": "demo", "title": "Cl", "provider": "codex",
            "account": "chatgpt", "model": "gpt-6.3-astra", "mode": "terminal", "cwd": self.tmp,
        })
        # Route must be owner-only (not in AGENT_ROUTES)
        self.assertFalse(barrier.agent_may("POST", "/api/agents/ink/credits", "demo"))
        accts = [
            {"name": "antigravity-a", "kind": "antigravity"},
            {"name": "antigravity-b", "kind": "antigravity"},
            {"name": "antigravity-parked", "kind": "antigravity"},
        ]
        use_all_out = {
            "antigravity-a": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}],
                "credits": {"remaining": 2500, "read_at": read_at, "read_at_epoch": now_s},
            },
            "antigravity-b": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}],
                "credits": {"remaining": 0, "read_at": read_at, "read_at_epoch": now_s},
            },
            "antigravity-parked": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 20, "resets": future}],
            },
        }
        use_tiny_room = {
            **use_all_out,
            "antigravity-b": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 99.9, "resets": future}],
                "credits": {"remaining": 0, "read_at": read_at, "read_at_epoch": now_s},
            },
        }
        use_expired_reset = {
            **use_all_out,
            "antigravity-b": {
                "read_at": read_at, "stale": False, "error": None,
                "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": past}],
                "credits": {"remaining": 0, "read_at": read_at, "read_at_epoch": now_s},
            },
        }
        self.store.set_setting("handoff", {**handoff.DEFAULTS, "parked": ["antigravity-parked"]})
        with mock.patch.object(discovery, "accounts", return_value=accts):
            a0 = self.store.agent("ink")
            self.assertFalse(a0["use_credits"])
            argv0 = terminals.launch_argv(a0, store=self.store, use=use_all_out)
            s0 = json.loads(argv0[argv0.index("--settings") + 1])
            self.assertIs(s0["useG1Credits"], False)

            h.handoff.set_usage(use_tiny_room)
            res_armed = h.set_use_credits("ink", True)
            self.assertTrue(res_armed["use_credits"])
            self.assertFalse(res_armed["use_credits_effective"])
            self.assertIn("antigravity-b", res_armed["use_credits_reason"])
            argv_gated = terminals.launch_argv(self.store.agent("ink"), store=self.store, use=use_tiny_room)
            s_gated = json.loads(argv_gated[argv_gated.index("--settings") + 1])
            self.assertIs(s_gated["useG1Credits"], False)
            argv_no_use = terminals.launch_argv(self.store.agent("ink"))
            self.assertIs(json.loads(argv_no_use[argv_no_use.index("--settings") + 1])["useG1Credits"], False)
            eff_exp, why_exp = handoff.extra_usage_effective(self.store, self.store.agent("ink"), use=use_expired_reset, now=now_s)
            self.assertFalse(eff_exp)
            self.assertIn("antigravity-b", why_exp)
            self.store.set_setting("handoff", {**handoff.DEFAULTS, "enabled": False, "parked": ["antigravity-parked"]})
            ex_gated = exhausted.account_exhaustion(self.store, self.store.agent("ink"), use=use_tiny_room, now=now_s)
            self.assertIsNotNone(ex_gated)
            self.assertIn("extra usage gated", ex_gated["reason"])
            self.store.set_setting("handoff", {**handoff.DEFAULTS, "enabled": True, "parked": ["antigravity-parked"]})

            h.handoff.set_usage(use_all_out)
            res = h.set_use_credits("ink", True)
            self.assertTrue(res["use_credits"])
            self.assertTrue(res["use_credits_effective"])
            self.assertEqual(res["use_credits_reason"], "all_base_exhausted")
            argv1 = terminals.launch_argv(self.store.agent("ink"), store=self.store, use=use_all_out)
            s1 = json.loads(argv1[argv1.index("--settings") + 1])
            self.assertIs(s1["useG1Credits"], True)

            use_reserve_room = {
                **use_all_out,
                "antigravity-a": {
                    "read_at": read_at, "stale": False, "error": None,
                    "limits": [{"key": "weekly", "label": "Weekly", "used": 95, "resets": future}],
                    "credits": {"remaining": 2500, "read_at": read_at, "read_at_epoch": now_s},
                },
            }
            eff_res, why_res = handoff.extra_usage_effective(self.store, self.store.agent("ink"), use=use_reserve_room, now=now_s)
            self.assertFalse(eff_res)
            self.assertIn("antigravity-a", why_res)

        # Non-Antigravity agent is refused
        with self.assertRaises(ValueError):
            h.set_use_credits("cl", True)


if __name__ == "__main__":
    unittest.main()
