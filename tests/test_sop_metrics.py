"""Synthetic verification suite M1-M6 + prerelease guards for Switchboard SOP Metrics (`sb_sop_metrics_v1`).

Zero live LLM calls, zero spend, zero owner alerts, zero changes to shape_radio or blind_review:
- M1: Candidate paths per frozen round (pre-freeze <= frozen_at <= adjudicated_at, post-freeze blocked
      without explicit is_correction+correction_ref, content-ID dedupe & collision rejection, partial/unfrozen separation)
- M2: Cheap falsification checks across rounds (round/attempt-independent check_test_id, content-ID collision
      rejection, strict bool is_cheap with omitted -> explicit unknown never defaulting True, idempotent attempt_id)
- M3: Total experiments before first >=1% verified win (exact Fraction boundary math 297/300 == 1%, strict JSON bool
      rejecting "false"/"0", distinct verifier_id != producer_id enforced, strict < cutoff + side-by-side including-win
      count, failed/retry separation, min & max directions, AND winner retraction recomputing cutoff to next verified
      winner or reverting cleanly to none_verified_yet / None!)
- M4: Missing/unlinked IDs, missing baseline, or pre-win state -> explicit status=unknown (0 fabricated zeros)
- M5: Deterministic repeatable append-only replay across hub restart + hash chain + retraction audit
- M6: Read-only boundary + zero shape_radio/blind_review mutation + barrier AGENT_ROUTES
"""
import os
import tempfile
import unittest

from switchboard import barrier, blind_review, shape_radio, sop_metrics
from switchboard.store import Store


class SopMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-sop-")
        self.db_path = os.path.join(self.tmp.name, "hub.db")
        self.store = Store(self.db_path)
        self.store.upsert_project({"id": "demo-proj", "name": "demo-proj"})

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_m1_candidate_paths_frozen_post_freeze_guard_and_collision_rejection(self):
        # Record 2 unique complete pre-freeze paths (one duplicated with identical spec), 1 partial, THEN freeze round r1!
        p1 = sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                      {"status": "complete", "path_spec": {"steps": ["s1", "s2", "s3"]}},
                                      round_id="r1", observed_at="2026-12-30T09:50:00Z")
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                 {"status": "complete", "path_spec": {"steps": ["s1", "s2", "s3"]}},
                                 round_id="r1", observed_at="2026-12-30T09:51:00Z")  # duplicate content_id!
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                 {"status": "complete", "path_spec": {"steps": ["s1", "s4", "s5"]}},
                                 round_id="r1", observed_at="2026-12-30T09:52:00Z")
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                 {"status": "partial", "path_spec": {"steps": ["s1"]}},
                                 round_id="r1", observed_at="2026-12-30T09:53:00Z")
        # Content-ID collision (same content_id with conflicting path_spec) MUST be rejected fail-closed!
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                     {"status": "complete", "path_content_id": p1["content_id"],
                                      "path_spec": {"steps": ["CONFLICTING"]}},
                                     round_id="r1", observed_at="2026-12-30T09:54:00Z")

        # Freeze r1 at 10:00 with adjudicated_at 10:05 (adjudicated < frozen rejected!)
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-a", "round_freeze",
                                     {"adjudicated_at": "2026-12-30T09:55:00Z"},
                                     round_id="r1", observed_at="2026-12-30T10:00:00Z")
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "round_freeze",
                                 {"adjudicated_at": "2026-12-30T10:05:00Z"},
                                 round_id="r1", observed_at="2026-12-30T10:00:00Z")

        # Post-freeze candidate_path WITHOUT explicit is_correction=True + correction_ref MUST BE REFUSED!
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                     {"status": "complete", "path_spec": {"steps": ["late"]}},
                                     round_id="r1", observed_at="2026-12-30T10:01:00Z")

        # Explicit post-freeze correction allowed, tracked SEPARATELY from frozen pre-freeze count!
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                 {"status": "complete", "path_spec": {"steps": ["late-corr"]},
                                  "is_correction": True, "correction_ref": "corr-1"},
                                 round_id="r1", observed_at="2026-12-30T10:02:00Z")

        # Unfrozen round r2 kept strictly separate
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "candidate_path",
                                 {"status": "complete", "path_spec": {"steps": ["u1", "u2"]}},
                                 round_id="r2", observed_at="2026-12-30T10:10:00Z")

        rep = sop_metrics.division_report(self.store, "demo-proj", "div-a")
        cp = rep["candidate_paths_per_round"]
        self.assertEqual(cp["status"], "measured")
        self.assertEqual(cp["per_frozen_round"]["r1"]["unique_complete_paths"], 2)
        self.assertEqual(cp["per_frozen_round"]["r1"]["post_freeze_correction_paths"], 1)
        self.assertEqual(cp["per_frozen_round"]["r1"]["unique_partial_paths_excluded"], 1)
        self.assertEqual(cp["unfrozen_rounds_excluded"], {"r2": 1})

    def test_m2_falsification_strict_is_cheap_idempotent_attempt_and_collision(self):
        # check_test_id MUST be independent of round/attempt metadata in test_spec!
        e1 = sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                      {"is_cheap": True, "outcome": "falsified", "attempt_id": "att-1",
                                       "test_spec": {"probe": "parity_1", "round_id": "r1", "attempt_id": "att-1"}},
                                      round_id="r1")
        # Duplicate ingest of exact same attempt_id MUST be idempotent (0 inflation)!
        e1_dup = sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                          {"is_cheap": True, "outcome": "falsified", "attempt_id": "att-1",
                                           "test_spec": {"probe": "parity_1", "round_id": "r1", "attempt_id": "att-1"}},
                                          round_id="r1")
        self.assertTrue(e1_dup.get("idempotent"))
        self.assertEqual(e1["id"], e1_dup["id"])

        # Same test in round r2 with new attempt_id produces IDENTICAL check_test_id -> counted as reuse!
        e2 = sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                      {"is_cheap": True, "outcome": "falsified", "attempt_id": "att-2",
                                       "test_spec": {"probe": "parity_1", "round_id": "r2", "attempt_id": "att-2"}},
                                      round_id="r2")
        self.assertEqual(e1["content_id"], e2["content_id"])

        # Distinct cheap test
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                 {"is_cheap": True, "outcome": "survived", "attempt_id": "att-3",
                                  "test_spec": {"probe": "bound_2"}}, round_id="r2")
        # Explicitly non-cheap -> excluded
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                 {"is_cheap": False, "outcome": "survived", "attempt_id": "att-4",
                                  "test_spec": {"probe": "full_eval"}}, round_id="r2")
        # Omitted is_cheap -> NEVER defaults to True! Recorded in unknown_cost_class_events!
        sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                 {"outcome": "survived", "attempt_id": "att-5",
                                  "test_spec": {"probe": "unclassified"}}, round_id="r2")
        # String "false" on is_cheap MUST be rejected fail-closed!
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                     {"is_cheap": "false", "outcome": "survived", "test_spec": {"probe": "bad"}},
                                     round_id="r2")
        # Content-ID collision on check_test_id MUST be rejected fail-closed!
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-a", "falsification_check",
                                     {"is_cheap": True, "check_test_id": e1["content_id"],
                                      "test_spec": {"probe": "DIFFERENT_DEF"}}, round_id="r2")

        rep = sop_metrics.division_report(self.store, "demo-proj", "div-a")
        cf = rep["cheap_falsification_checks"]
        self.assertEqual(cf["unique_cheap_test_ids_count"], 2)
        self.assertEqual(cf["total_cheap_attempts"], 3)  # att-1 deduped!
        self.assertEqual(cf["repeat_or_reuse_count"], 1)
        self.assertEqual(cf["non_cheap_attempts_excluded"], 1)
        self.assertEqual(len(cf["unknown_cost_class_events"]), 1)

    def test_m3_exact_fraction_strict_bool_distinct_verifier_and_winner_retraction(self):
        # Exact Fraction boundary: baseline=300, 1% win requires <= 297 (exact 3/300 == 1% with zero float drift!)
        sop_metrics.set_scope(self.store, "demo-proj", "div-min", {
            "win_threshold_pct": "1.0", "baseline_value": "300", "baseline_ref": "base-v1",
            "metric_unit": "bytes", "metric_direction": "min",
        })
        # Strict JSON boolean check: string "false" MUST raise ValueError (never bool("false") -> True!)
        with self.assertRaises(ValueError):
            sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
                "experiment_id": "exp-badbool", "attempt_kind": "completed", "metric_value": "290",
                "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": "false",
                "verifier_id": "aud-1", "producer_id": "prod-1", "verification_ref": "att-x",
                "completed_at": "2026-12-30T09:59:00Z",
            })

        # E1: below threshold (297.0001 -> < 1% exact!)
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-1", "attempt_kind": "completed", "metric_value": "297.0001",
            "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": True,
            "producer_id": "prod-1", "verifier_id": "aud-1", "verification_ref": "att-1",
            "completed_at": "2026-12-30T10:00:00Z",
        }, round_id="r1")
        # Failed & retry attempts BEFORE first win (kept separate!)
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-f1", "attempt_kind": "failed", "completed_at": "2026-12-30T10:02:00Z",
        }, round_id="r1")
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-1", "attempt_kind": "retry", "completed_at": "2026-12-30T10:03:00Z",
        }, round_id="r1")
        # E2: beats threshold (290), BUT self-verified (verifier_id == producer_id!) -> IGNORED!
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-2-selfver", "attempt_kind": "completed", "metric_value": "290",
            "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": True,
            "producer_id": "prod-1", "verifier_id": "prod-1", "verification_ref": "att-self",
            "completed_at": "2026-12-30T10:05:00Z",
        }, round_id="r1")
        # E3: exact 297 (exact 1% = 3/300), distinct verifier aud-1 != prod-1 -> Winner #1!
        ev_win1 = sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-3-win1", "attempt_kind": "completed", "metric_value": "297",
            "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": True,
            "producer_id": "prod-1", "verifier_id": "aud-1", "verification_ref": "att-win1",
            "completed_at": "2026-12-30T10:10:00Z",
        }, round_id="r1")
        # E4: non-win between Winner #1 and Winner #2
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-4", "attempt_kind": "completed", "metric_value": "299",
            "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": True,
            "producer_id": "prod-1", "verifier_id": "aud-1", "verification_ref": "att-4",
            "completed_at": "2026-12-30T10:15:00Z",
        }, round_id="r2")
        # E5: 294 (2% gain), distinct verifier aud-2 != prod-1 -> Winner #2!
        ev_win2 = sop_metrics.append_event(self.store, "demo-proj", "div-min", "experiment", {
            "experiment_id": "exp-5-win2", "attempt_kind": "completed", "metric_value": "294",
            "metric_unit": "bytes", "baseline_ref": "base-v1", "independently_verified": True,
            "producer_id": "prod-1", "verifier_id": "aud-2", "verification_ref": "att-win2",
            "completed_at": "2026-12-30T10:20:00Z",
        }, round_id="r2")

        # Initial replay: Winner #1 is exp-3-win1 -> before=2 (exp-1, exp-2-selfver), including=3!
        rep1 = sop_metrics.division_report(self.store, "demo-proj", "div-min")
        ex1 = rep1["experiments_to_first_win"]
        self.assertEqual(ex1["winner_status"], "verified_winner_found")
        self.assertEqual(ex1["first_verified_winner"]["experiment_id"], "exp-3-win1")
        self.assertEqual(ex1["first_verified_winner"]["pct_improvement_exact"], "1/1")
        self.assertEqual(ex1["experiments_before_first_win"], 2)
        self.assertEqual(ex1["experiments_including_first_win"], 3)
        self.assertEqual(ex1["failed_attempts_before_first_win"], 1)
        self.assertEqual(ex1["retry_attempts_before_first_win"], 1)
        self.assertEqual(len(ex1["unverified_or_invalid_verifier_hits_ignored"]), 1)
        self.assertIn("verifier_equals_producer", ex1["unverified_or_invalid_verifier_hits_ignored"][0]["reasons"])

        # Retract Winner #1 -> cutoff recomputes deterministically to Winner #2 (before=3, including=4)!
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "retract",
                                 {"target_event_id": ev_win1["id"], "reason": "audit defect"})
        rep2 = sop_metrics.division_report(self.store, "demo-proj", "div-min")
        ex2 = rep2["experiments_to_first_win"]
        self.assertEqual(ex2["first_verified_winner"]["experiment_id"], "exp-5-win2")
        self.assertEqual(ex2["experiments_before_first_win"], 3)
        self.assertEqual(ex2["experiments_including_first_win"], 4)

        # Retract Winner #2 -> no verified winners remain -> reverts to none_verified_yet / None!
        sop_metrics.append_event(self.store, "demo-proj", "div-min", "retract",
                                 {"target_event_id": ev_win2["id"], "reason": "baseline mismatch"})
        rep3 = sop_metrics.division_report(self.store, "demo-proj", "div-min")
        ex3 = rep3["experiments_to_first_win"]
        self.assertEqual(ex3["winner_status"], "none_verified_yet")
        self.assertEqual(ex3["status"], "unknown_until_verified_win")
        self.assertIsNone(ex3["first_verified_winner"])
        self.assertIsNone(ex3["experiments_before_first_win"])
        self.assertIsNone(ex3["experiments_including_first_win"])

        # max direction exact boundary: baseline=50, 1% win >= 50.5
        sop_metrics.set_scope(self.store, "demo-proj", "div-max", {
            "win_threshold_pct": "1", "baseline_value": "50", "metric_unit": "score", "metric_direction": "max",
        })
        sop_metrics.append_event(self.store, "demo-proj", "div-max", "experiment", {
            "experiment_id": "m1", "attempt_kind": "completed", "metric_value": "50.4999",
            "metric_unit": "score", "independently_verified": True, "producer_id": "p1",
            "verifier_id": "v1", "verification_ref": "att-m1", "completed_at": "2026-12-30T11:00:00Z",
        })
        sop_metrics.append_event(self.store, "demo-proj", "div-max", "experiment", {
            "experiment_id": "m2", "attempt_kind": "completed", "metric_value": "50.5",
            "metric_unit": "score", "independently_verified": True, "producer_id": "p1",
            "verifier_id": "v1", "verification_ref": "att-m2", "completed_at": "2026-12-30T11:05:00Z",
        })
        rmax = sop_metrics.division_report(self.store, "demo-proj", "div-max")["experiments_to_first_win"]
        self.assertEqual(rmax["first_verified_winner"]["experiment_id"], "m2")
        self.assertEqual(rmax["experiments_before_first_win"], 1)
        self.assertEqual(rmax["experiments_including_first_win"], 2)

    def test_m4_missing_ids_and_incomplete_scope_emit_unknown_never_zero(self):
        rep_empty = sop_metrics.division_report(self.store, "demo-proj", "div-empty")
        self.assertEqual(rep_empty["candidate_paths_per_round"]["status"], "unknown")
        self.assertEqual(rep_empty["cheap_falsification_checks"]["status"], "unknown")
        self.assertIsNone(rep_empty["cheap_falsification_checks"]["unique_cheap_test_ids_count"])
        self.assertEqual(rep_empty["experiments_to_first_win"]["status"], "unknown")
        self.assertIsNone(rep_empty["experiments_to_first_win"]["experiments_before_first_win"])
        self.assertIn("nonzero_baseline_value", rep_empty["experiments_to_first_win"]["scope_missing_fields"])

        sop_metrics.append_event(self.store, "demo-proj", "div-empty", "experiment", {"attempt_kind": "completed"})
        sop_metrics.append_event(self.store, "demo-proj", "div-empty", "falsification_check", {"is_cheap": True})
        rep2 = sop_metrics.division_report(self.store, "demo-proj", "div-empty")
        self.assertEqual(len(rep2["experiments_to_first_win"]["unknown_or_unlinked_events"]), 1)
        self.assertEqual(len(rep2["cheap_falsification_checks"]["unknown_or_unlinked_events"]), 1)

    def test_m5_deterministic_repeatable_replay_across_restart_and_hash_chain(self):
        sop_metrics.set_scope(self.store, "demo-proj", "div-rep", {
            "win_threshold_pct": "1.0", "baseline_value": "200", "metric_unit": "ms", "metric_direction": "min",
        })
        sop_metrics.append_event(self.store, "demo-proj", "div-rep", "candidate_path",
                                 {"status": "complete", "path_spec": ["a", "b"]},
                                 round_id="r1", observed_at="2026-12-30T09:50:00Z")
        sop_metrics.append_event(self.store, "demo-proj", "div-rep", "round_freeze", {},
                                 round_id="r1", observed_at="2026-12-30T10:00:00Z")
        ev_f = sop_metrics.append_event(self.store, "demo-proj", "div-rep", "falsification_check",
                                        {"is_cheap": True, "outcome": "falsified", "test_spec": "t1"}, round_id="r1")
        sop_metrics.append_event(self.store, "demo-proj", "div-rep", "retract",
                                 {"target_event_id": ev_f["id"], "reason": "dup"})
        rep_before = sop_metrics.division_report(self.store, "demo-proj", "div-rep")
        self.assertTrue(rep_before["ledger"]["hash_chain_ok"])
        self.assertEqual(rep_before["ledger"]["retracted_events"], 1)

        # Simulate hub restart: reopen Store from SQLite -> byte-identical replay_sha256!
        self.store.db.close()
        self.store = Store(self.db_path)
        rep_after = sop_metrics.division_report(self.store, "demo-proj", "div-rep")
        self.assertEqual(rep_before["replay_sha256"], rep_after["replay_sha256"])
        self.assertEqual(rep_before, rep_after)

    def test_m6_boundaries_barrier_routes_and_zero_radio_blind_review_mutation(self):
        for method, path in (
            ("GET", "/api/projects/proj-alpha/sop"),
            ("GET", "/api/projects/proj-alpha/sop/replay"),
            ("POST", "/api/projects/proj-alpha/sop/scope"),
            ("POST", "/api/projects/proj-alpha/sop/events"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"blocked: {method} {path}")

        sv = sop_metrics.status_view(self.store, "demo-proj")
        self.assertTrue(sv["boundaries"]["read_only_reporting"])
        self.assertIn("event_contract", sv)
        self.assertFalse(sv["boundaries"]["auto_promote"])
        self.assertFalse(sv["boundaries"]["auto_spend"])
        self.assertFalse(shape_radio.get_config(self.store, "demo-proj")["enabled"])
        self.assertFalse(blind_review.get_config(self.store, "demo-proj")["enabled"])


if __name__ == "__main__":
    unittest.main()
