"""Synthetic verification suite for Observational Indistinguishability Alerts (`sb_obs_indist_v1`).

Zero live owner notifications, zero live LLM calls, zero changes to blind_review_v1:
- Default OFF + safe paired-delivery dry-run
- Exact Fraction retained observation equality (1 == 1.0 == "1.00", while 1.000001 != 1.0)
- Shared paired alert ID delivered to BOTH owner AND live investigating agent
- Symmetric deduplication across (A,B)==(B,A), reruns, hub restarts, and agents
- Strict negative exclusions: missing/provisional data, sampling noise, plateau, co-failure,
  mismatched units/criterion/constraints, missing separating_observation_needed, self-verifier, unadjudicated
- Quiet hours (23:45-07:00 America/Los_Angeles) -> queued durably for 07:00 wake-brief flush across hub restart
- Fleet HALT guard
- Resolution ONLY via separating_evidence_ref or explicit withdrawal, preserving original witness immutably
- Barrier AGENT_ROUTES + league.tick() hook
"""
from datetime import datetime
import copy
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo

from switchboard import barrier, blind_review, league, obs_indist
from switchboard.store import Store, now


class _FakeHub:
    def __init__(self, store):
        self.s = store
        self.notifies = []

    def notify(self, agent, text, kind="notify", level="need", idem=None, project=None, source=None, paths=()):
        self.notifies.append({"agent": agent, "text": text, "kind": kind, "level": level,
                              "idem": idem, "project": project, "source": source})
        return {"id": idem or "n-stub"}


def _add_live_lead(store, aid="lead-agent-1", project="demo-proj"):
    ts = now()
    store.upsert_project({"id": project, "name": project, "lead": aid})
    store.x(
        "INSERT INTO agents(id,project,provider,account,model,mode,state,paused,gone,last_activity,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (aid, project, "antigravity", "antigravity", "gemini-4-neon-xhigh", "terminal", "idle", 0, 0, ts, ts),
    )


def _valid_witness():
    return {
        "division": "div-1",
        "decision_scope_id": "scope-pairwise-1",
        "adjudicated": True,
        "producer_id": "agent-prod",
        "verifier_id": "agent-auditor",
        "verification_ref": "att-verify-01",
        "separating_observation_needed": "Measure 3-way joint marginal P(X,Y,Z) on matched split",
        "case_a": {
            "case_id": "case-A",
            "admissible": True,
            "is_provisional": False,
            "sampling_noise_only": False,
            "observation_status": "measured",
            "receipt_ref": "att-rec-a",
            "units": "bytes",
            "decision_criterion": "min_expected_paid_bytes",
            "constraints": [{"max_err": 0.01}, {"decode_ok": True}],
            "retained_observations": {"pair_xy": 1.0, "pair_yz": "0.50", "marg_x": [1, 2]},
            "implied_action": "ACT_ALPHA",
            "threshold_outcome": "PASS",
        },
        "case_b": {
            "case_id": "case-B",
            "admissible": True,
            "is_provisional": False,
            "sampling_noise_only": False,
            "observation_status": "measured",
            "receipt_ref": "att-rec-b",
            "units": "BYTES",
            "decision_criterion": "min_expected_paid_bytes",
            "constraints": [{"decode_ok": True}, {"max_err": 0.01}],  # different list order, same canonical set!
            "retained_observations": {"marg_x": ["1.0", 2.0], "pair_yz": 0.5, "pair_xy": 1},  # exact rational equality!
            "implied_action": "ACT_BETA",
            "threshold_outcome": "FAIL",
        },
    }


class ObsIndistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-oia-")
        self.db_path = os.path.join(self.tmp.name, "hub.db")
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)
        _add_live_lead(self.store)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_default_off_and_safe_dry_run(self):
        w = _valid_witness()
        day_ep = datetime(2026, 12, 31, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()

        # Default OFF submit: 0 alerts persisted, 0 owner notifies, 0 agent messages!
        r_off = obs_indist.submit_witness(self.hub, "demo-proj", w, dry_run=False, now_s=day_ep)
        self.assertFalse(r_off["enabled"])
        self.assertFalse(r_off["owner_notified"])
        self.assertFalse(r_off["agent_notified"])
        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(len(self.store.q("SELECT * FROM obs_indist_alerts")), 0)
        self.assertFalse(blind_review.get_config(self.store, "demo-proj")["enabled"])

        # Dry-run preview: validates witness & planned delivery with 0 writes and 0 notifications!
        r_dry = obs_indist.submit_witness(self.hub, "demo-proj", w, dry_run=True, ignore_opt_in=True, now_s=day_ep)
        self.assertTrue(r_dry["triggered"])
        self.assertTrue(r_dry["would_alert"])
        self.assertEqual(r_dry["planned_owner_delivery"], "live_paired_delivered")
        self.assertEqual(r_dry["planned_agent_target"], "lead-agent-1")
        self.assertFalse(r_dry["owner_notified"])
        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(len(self.store.q("SELECT * FROM obs_indist_alerts")), 0)

    def test_exact_match_paired_delivery_and_symmetric_dedupe_across_restart(self):
        obs_indist.set_config(self.store, "demo-proj", {"enabled": True})
        w_ab = _valid_witness()
        day_ep = datetime(2026, 12, 31, 14, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()

        # Submit (A, B) during daytime -> ONE shared alert ID delivered to BOTH owner AND investigating agent!
        r1 = obs_indist.submit_witness(self.hub, "demo-proj", w_ab, actor="agent-1", now_s=day_ep)
        self.assertTrue(r1["triggered"])
        self.assertFalse(r1["idempotent"])
        self.assertTrue(r1["owner_notified"])
        self.assertTrue(r1["agent_notified"])
        aid = r1["alert"]["id"]
        self.assertTrue(aid.startswith("oia-"))
        self.assertEqual(len(self.hub.notifies), 1)
        self.assertIn(aid, self.hub.notifies[0]["text"])
        msgs = self.store.q("SELECT to_agent, body FROM messages")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["to_agent"], "lead-agent-1")
        self.assertIn(aid, msgs[0]["body"])

        # Symmetric reverse (B, A) from a different agent -> idempotent, SAME alert ID, 0 new shouts!
        w_ba = copy.deepcopy(w_ab)
        w_ba["case_a"], w_ba["case_b"] = w_ba["case_b"], w_ba["case_a"]
        r2 = obs_indist.submit_witness(self.hub, "demo-proj", w_ba, actor="agent-2", now_s=day_ep + 30.0)
        self.assertTrue(r2["idempotent"])
        self.assertEqual(r2["alert"]["id"], aid)
        self.assertFalse(r2["owner_notified"])
        self.assertFalse(r2["agent_notified"])

        # Simulate HUB RESTART and rerun (B, A) -> STILL idempotent, 0 duplicate alerts!
        self.store.db.close()
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)
        r3 = obs_indist.submit_witness(self.hub, "demo-proj", w_ba, actor="agent-3", now_s=day_ep + 120.0)
        self.assertTrue(r3["idempotent"])
        self.assertEqual(r3["alert"]["id"], aid)
        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(len(self.store.q("SELECT * FROM obs_indist_alerts")), 1)

    def test_strict_negative_exclusions_never_shout(self):
        obs_indist.set_config(self.store, "demo-proj", {"enabled": True})
        day_ep = datetime(2026, 12, 31, 14, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()

        def _mut(fn):
            w = _valid_witness()
            fn(w)
            return w

        cases = [
            ("provisional", _mut(lambda w: w["case_a"].update({"is_provisional": True}))),
            ("missing_status", _mut(lambda w: w["case_b"].update({"observation_status": "pending"}))),
            ("unknown_status", _mut(lambda w: w["case_a"].update({"observation_status": "unknown"}))),
            ("null_in_obs", _mut(lambda w: w["case_a"]["retained_observations"].update({"pair_xy": None}))),
            ("sampling_noise_flag", _mut(lambda w: w.update({"sampling_noise_only": True}))),
            ("tiny_numeric_diff_noise", _mut(lambda w: w["case_b"]["retained_observations"].update({"pair_xy": 1.000001}))),
            ("mere_plateau", _mut(lambda w: w["case_b"].update({"implied_action": "ACT_ALPHA", "threshold_outcome": "PASS"}))),
            ("mere_cofailure", _mut(lambda w: (w["case_a"].update({"implied_action": "ABORT", "threshold_outcome": "FAIL"}),
                                               w["case_b"].update({"implied_action": "ABORT", "threshold_outcome": "FAIL"})))),
            ("mismatched_units", _mut(lambda w: w["case_b"].update({"units": "bpt"}))),
            ("mismatched_criterion", _mut(lambda w: w["case_b"].update({"decision_criterion": "other"}))),
            ("mismatched_constraints", _mut(lambda w: w["case_b"].update({"constraints": [{"max_err": 0.05}]}))),
            ("missing_sep_obs", _mut(lambda w: w.update({"separating_observation_needed": ""}))),
            ("unadjudicated", _mut(lambda w: w.update({"adjudicated": False}))),
            ("bad_bool_string", _mut(lambda w: w.update({"adjudicated": "true"}))),
            ("self_verifier", _mut(lambda w: w.update({"verifier_id": "agent-prod"}))),
            ("same_case_id", _mut(lambda w: w["case_b"].update({"case_id": "case-A"}))),
            ("huge_exponent_overflow", _mut(lambda w: (w["case_a"]["retained_observations"].update({"pair_xy": "1e400"}),
                                                       w["case_b"]["retained_observations"].update({"pair_xy": "1e400"})))),
            ("case_scope_mismatch", _mut(lambda w: w["case_b"].update({"decision_scope_id": "other-scope"}))),
            ("explicit_plateau_flag", _mut(lambda w: w.update({"is_plateau": True}))),
            ("equal_outcome_one_blank_action", _mut(lambda w: (w["case_a"].update({"implied_action": "ACT_ALPHA", "threshold_outcome": "PASS"}),
                                                               w["case_b"].update({"implied_action": "", "threshold_outcome": "PASS"})))),
            ("action_only_vs_outcome_only", _mut(lambda w: (w["case_a"].update({"implied_action": "ACT_ALPHA", "threshold_outcome": ""}),
                                                            w["case_b"].update({"implied_action": "", "threshold_outcome": "FAIL"})))),
        ]
        for label, bad_w in cases:
            res = obs_indist.submit_witness(self.hub, "demo-proj", bad_w, now_s=day_ep)
            self.assertFalse(res["triggered"], f"negative exclusion failed to block {label}: {res}")
            self.assertFalse(res["owner_notified"])
            self.assertFalse(res["agent_notified"])

        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(len(self.store.q("SELECT * FROM obs_indist_alerts")), 0)

        # Explicit "unknown" for separating_observation_needed IS allowed!
        w_unk = _valid_witness()
        w_unk["separating_observation_needed"] = "unknown"
        r_ok = obs_indist.submit_witness(self.hub, "demo-proj", w_unk, now_s=day_ep)
        self.assertTrue(r_ok["triggered"])
        self.assertEqual(r_ok["alert"]["separating_observation_needed"], "unknown")

    def test_quiet_hours_wake_brief_flush_across_restart_and_halt(self):
        obs_indist.set_config(self.store, "demo-proj", {
            "enabled": True, "quiet_hours_window": "23:45-07:00", "quiet_hours_tz": "America/Los_Angeles",
        })
        la = ZoneInfo("America/Los_Angeles")
        night_ep = datetime(2026, 12, 31, 23, 55, tzinfo=la).timestamp()

        # During quiet hours: owner MUST NOT be woken; alert queues durably for 07:00 wake brief!
        r_n = obs_indist.submit_witness(self.hub, "demo-proj", _valid_witness(), now_s=night_ep)
        self.assertTrue(r_n["triggered"])
        self.assertFalse(r_n["owner_notified"])
        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(r_n["alert"]["owner_delivery_state"], "queued_for_0700_wake_brief")
        self.assertTrue(r_n["alert"]["owner_wake_due_at"])
        aid = r_n["alert"]["id"]

        # Simulate HUB RESTART overnight!
        self.store.db.close()
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

        # 06:59 PST -> STILL quiet hours, 0 flush!
        t_659 = datetime(2027, 1, 1, 6, 59, tzinfo=la).timestamp()
        self.assertEqual(obs_indist.tick(self.hub, project="demo-proj", now_s=t_659)["flushed"], [])
        self.assertEqual(len(self.hub.notifies), 0)

        # 07:00 PST -> flushes ONCE into 07:00 wake brief!
        t_700 = datetime(2027, 1, 1, 7, 0, tzinfo=la).timestamp()
        f1 = obs_indist.tick(self.hub, project="demo-proj", now_s=t_700)
        self.assertEqual(len(f1["flushed"]), 1)
        self.assertEqual(f1["flushed"][0]["alert_id"], aid)
        self.assertEqual(len(self.hub.notifies), 1)
        # Idempotent on subsequent daytime ticks
        self.assertEqual(obs_indist.tick(self.hub, project="demo-proj", now_s=t_700 + 60.0)["flushed"], [])

        # HALT prevents live shouting
        halt_p = os.path.join(self.store.state_dir, "HALT")
        with open(halt_p, "w") as f:
            f.write("halt\n")
        try:
            w2 = _valid_witness()
            w2["decision_scope_id"] = "scope-halt-test"
            rh = obs_indist.submit_witness(self.hub, "demo-proj", w2, now_s=t_700 + 120.0)
            self.assertFalse(rh["owner_notified"])
            self.assertFalse(rh["agent_notified"])
            self.assertEqual(rh["alert"]["owner_delivery_state"], "held_halt")
        finally:
            os.unlink(halt_p)

    def test_resolution_withdrawal_and_immutable_witness(self):
        obs_indist.set_config(self.store, "demo-proj", {"enabled": True})
        day_ep = datetime(2026, 12, 31, 13, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
        r1 = obs_indist.submit_witness(self.hub, "demo-proj", _valid_witness(), now_s=day_ep)
        aid = r1["alert"]["id"]
        orig_row = self.store.one("SELECT witness_json, witness_sha256, fingerprint FROM obs_indist_alerts WHERE id=?", (aid,))

        # Resolve without separating_evidence_ref OR reusing an existing witness receipt MUST fail closed!
        with self.assertRaises(ValueError):
            obs_indist.resolve_alert(self.store, "demo-proj", aid, "resolve", separating_evidence_ref="")
        with self.assertRaises(ValueError):
            obs_indist.resolve_alert(self.store, "demo-proj", aid, "resolve", separating_evidence_ref="att-rec-a")
        # Resolve with NEW separating_evidence_ref succeeds AND preserves original witness immutably!
        res = obs_indist.resolve_alert(self.store, "demo-proj", aid, "resolve",
                                       separating_evidence_ref="att-new-3way-obs", reason="separated by 3-way marginal")
        self.assertEqual(res["status"], "RESOLVED")
        self.assertEqual(res["separating_evidence_ref"], "att-new-3way-obs")
        after_row = self.store.one("SELECT witness_json, witness_sha256, fingerprint FROM obs_indist_alerts WHERE id=?", (aid,))
        self.assertEqual(orig_row, after_row)
        # Re-mutating a terminal alert MUST fail closed!
        with self.assertRaises(ValueError):
            obs_indist.resolve_alert(self.store, "demo-proj", aid, "withdraw", reason="late overwrite")

        # Withdraw on a second alert requires reason AND preserves witness immutably!
        w2 = _valid_witness()
        w2["decision_scope_id"] = "scope-2"
        r2 = obs_indist.submit_witness(self.hub, "demo-proj", w2, now_s=day_ep)
        aid2 = r2["alert"]["id"]
        orig2 = self.store.one("SELECT witness_json, witness_sha256 FROM obs_indist_alerts WHERE id=?", (aid2,))
        with self.assertRaises(ValueError):
            obs_indist.resolve_alert(self.store, "demo-proj", aid2, "withdraw", reason="")
        wd = obs_indist.resolve_alert(self.store, "demo-proj", aid2, "withdraw", reason="retracted source receipt")
        self.assertEqual(wd["status"], "WITHDRAWN")
        after2 = self.store.one("SELECT witness_json, witness_sha256 FROM obs_indist_alerts WHERE id=?", (aid2,))
        self.assertEqual(orig2, after2)

    def test_barrier_routes_and_league_tick_hook(self):
        for method, path in (
            ("GET", "/api/projects/proj-alpha/obs-indist"),
            ("GET", "/api/projects/proj-alpha/obs-indist/wake-brief"),
            ("POST", "/api/projects/proj-alpha/obs-indist/dry-run"),
            ("POST", "/api/projects/proj-alpha/obs-indist/submit"),
            ("POST", "/api/projects/proj-alpha/obs-indist/config"),
            ("POST", "/api/projects/proj-alpha/obs-indist/oia-123/resolve"),
            ("POST", "/api/projects/proj-alpha/obs-indist/oia-123/withdraw"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"blocked: {method} {path}")
            self.assertFalse(barrier.anonymous_may(method, path), f"anon leak: {method} {path}")

        # Cross-project investigating_agent config rejected fail-closed!
        _add_live_lead(self.store, aid="other-lead-1", project="other-proj")
        with self.assertRaises(ValueError):
            obs_indist.set_config(self.store, "demo-proj", {"investigating_agent": "other-lead-1"})

        out = league.tick(self.hub, project="demo-proj", dry_run=True)
        self.assertIn("obs_indist", out)
        self.assertEqual(out["obs_indist"]["schema"], "sb_obs_indist_v1")


if __name__ == "__main__":
    unittest.main()
