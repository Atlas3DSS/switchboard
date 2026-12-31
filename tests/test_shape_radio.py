"""Synthetic verification suite S1-S6 for Switchboard Shape Radio (`sb_shape_radio_v1`).

Zero live LLM calls, zero real owner inbox pings, zero blind_review_v1 mutations:
- S1: Default OFF everywhere (0 nudges, 0 sleep activation, paid spend rejected, blind_review untouched)
- S2: Dynamic 3-seat routing via nodes.seats() (zero hardcoded names; NEVER wakes idle/paused/stopped seats)
- S3: All 8 shape detectors, adjacent matched-series steps (catching A->B->A), separate per-unit floors,
      explicit min/max direction, distinct pending vs measured_zero vs unknown, resolution/retraction, later_outcome
- S3b: Negative tests confirming 0 false pairs across different source_id, mixed units, or different window/phase
- S4: Dedupe, cooldown, explicit meter_state vs nudge_state separation, zero unblinding of blind_review_*
- S5: Recurring nightly DST-aware ZoneInfo (23:45-07:00 America/Los_Angeles incl. Spring-Forward DST),
      overnight local/token/nudge caps, HALT pause, hub-restart daytime auto-revert, Wake-Up Brief preserving
      raw obs_id + observed_at timestamps separately
- S6: Barrier AGENT_ROUTES + league.tick() hook integration
"""
from datetime import datetime, timezone
import inspect
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo

from switchboard import barrier, blind_review, league, shape_radio
from switchboard.store import Store, iso_from_epoch, now


class _FakeHub:
    def __init__(self, store):
        self.s = store


def _seed_div(store, project="demo-proj", division="div-1", *, direction="min", metric="bytes", target=None):
    store.upsert_project({"id": project, "name": project})
    body = {
        "slug": division, "title": division, "kind": "bracket",
        "primary_metric": metric, "direction": direction, "current_regime": "ph-1", "delay_obs": 0,
    }
    if target is not None:
        body["target_value"] = target
    league.upsert_division(store, project, body, actor="owner")


def _add_agent(store, aid, *, project="demo-proj", model="gemini-4-neon-xhigh", provider="antigravity",
               state="idle", paused=False, gone=False, last_activity=None):
    ts = last_activity or now()
    store.x(
        "INSERT INTO agents(id,project,provider,account,model,mode,state,paused,gone,last_activity,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (aid, project, provider, provider, model, "terminal", state, int(paused), int(gone), ts, ts),
    )


class ShapeRadioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-radio-")
        self.db_path = os.path.join(self.tmp.name, "hub.db")
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_s1_default_off_zero_nudges_and_blind_review_untouched(self):
        _seed_div(self.store)
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "srcA",
            "observed_at": "2026-12-30T10:00:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "srcA",
            "observed_at": "2026-12-30T10:05:00Z", "observation_status": "measured",
            "primary_value": 120.0, "cost_or_size": 120.0, "error_value": 0.05,
        })
        # Default OFF: 0 nudges emitted, 0 sleep sessions, blind_review stays OFF
        res = shape_radio.tick(self.hub, project="demo-proj")
        self.assertFalse(res["results"][0]["enabled"])
        self.assertEqual(res["results"][0]["emitted"], [])
        self.assertEqual(len(self.store.q("SELECT * FROM shape_radio_nudges")), 0)
        self.assertFalse(blind_review.get_config(self.store, "demo-proj")["enabled"])

        # Paid spend / expansion strictly rejected fail-closed
        with self.assertRaises(ValueError):
            shape_radio.set_config(self.store, "demo-proj", {"paid_spend_allowed": True})
        with self.assertRaises(ValueError):
            shape_radio.set_config(self.store, "demo-proj", {"auto_revert_daytime": False})

    def test_s2_dynamic_seat_routing_and_never_wakes_idle_seats(self):
        _seed_div(self.store, target=50.0)
        # Dynamic non-hardcoded agent names across the 3 floors:
        # - lead: live & opted-in -> live_active_seat
        # - middle: stale (48h idle) & opted-in -> MUST NOT wake! queued_meter_and_brief
        # - basement: live but NOT opted-in -> queued_meter_and_brief
        _add_agent(self.store, "custom-top-pm", model="gemini-4-neon-xhigh", state="idle",
                   last_activity=iso_from_epoch(1_700_000_000.0))
        _add_agent(self.store, "custom-mid-worker", model="gemini-4-carbon-high", state="idle",
                   last_activity=iso_from_epoch(1_700_000_000.0 - 48 * 3600))
        _add_agent(self.store, "custom-base-eng", provider="codex", model="gpt-6.3-astra", state="idle",
                   last_activity=iso_from_epoch(1_700_000_000.0))
        # Also mark agents' last_activity recent for nodes.seats() wall-clock check on top & basement only
        self.store.x("UPDATE agents SET last_activity=? WHERE id IN ('custom-top-pm','custom-base-eng')", (now(),))
        self.store.x("UPDATE agents SET last_activity='2025-01-01T00:00:00Z' WHERE id='custom-mid-worker'")

        shape_radio.set_config(self.store, "demo-proj", {
            "enabled": True, "active_nudge_seats": ["lead", "middle"],
        })
        # Trigger signals on all 3 layers (basement cost_vs_error, middle proxy_vs_outcome, lead budget_crossing)
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "arm1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "run1",
            "observed_at": "2026-12-30T10:00:00Z", "observation_status": "measured",
            "primary_value": 40.0, "cost_or_size": 100.0, "error_value": 0.01,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "arm1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "run1",
            "observed_at": "2026-12-30T10:05:00Z", "observation_status": "measured",
            "primary_value": 40.0, "cost_or_size": 110.0, "error_value": 0.05,
            "proxy_delta": 5.0, "outcome_delta": -4.0,
        })

        res = shape_radio.tick(self.hub, project="demo-proj", now_s=1_700_000_000.0)
        emitted = {e["seat"]: e for e in res["results"][0]["emitted"]}
        self.assertEqual(emitted["lead"]["target_agent"], "custom-top-pm")
        self.assertEqual(emitted["lead"]["delivery_mode"], "live_active_seat")
        # Stale middle seat MUST NOT be woken even though listed in active_nudge_seats!
        self.assertEqual(emitted["middle"]["delivery_mode"], "queued_meter_and_brief")
        self.assertFalse(emitted["middle"]["woke_seat"])
        # Non-opted basement seat queues durably on meter + brief only
        self.assertEqual(emitted["basement"]["delivery_mode"], "queued_meter_and_brief")
        self.assertFalse(emitted["basement"]["woke_seat"])

        # Only custom-top-pm received a message; custom-mid-worker and custom-base-eng received ZERO messages!
        msgs = self.store.q("SELECT to_agent FROM messages")
        self.assertEqual([m["to_agent"] for m in msgs], ["custom-top-pm"])

    def test_s3_all_eight_detectors_adjacent_aba_per_unit_floors_and_evidence_lifecycle(self):
        _seed_div(self.store, direction="max", metric="bytes", target=200.0)
        shape_radio.set_config(self.store, "demo-proj", {
            "enabled": True,
            "material_floors": {"bytes": 5.0, "cost_or_size": 5.0, "error_value": 0.005, "recovery_delta": 0.1},
        })

        # Distinct pending vs measured_zero vs unknown validation
        with self.assertRaises(ValueError):
            shape_radio.add_evidence_record(self.store, "demo-proj", {
                "division": "div-1", "units": "bytes", "observation_status": "pending", "primary_value": 10.0,
            })
        with self.assertRaises(ValueError):
            shape_radio.add_evidence_record(self.store, "demo-proj", {
                "division": "div-1", "units": "bytes", "observation_status": "measured_zero", "primary_value": 1.0,
            })
        ev_pending = shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s-pend", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T09:00:00Z", "observation_status": "pending",
        })
        ev_zero = shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s-zero", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T09:01:00Z", "observation_status": "measured_zero",
        })
        self.assertIsNone(ev_pending["primary_value"])
        self.assertEqual(ev_zero["primary_value"], 0.0)

        # A -> B -> A adjacent step divergence (first=100/0.01, mid=120/0.03, last=100/0.01):
        # First-vs-last would see delta=0! Adjacent step 1->2 catches cost +20 (>5) & error +0.02 (>0.005)!
        ev1 = shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armA", "entry_id": "armA", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:00:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01, "recovery_delta": 0.4,
        })
        ev2 = shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armA", "entry_id": "armA", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:05:00Z", "observation_status": "measured",
            "primary_value": 130.0, "cost_or_size": 120.0, "error_value": 0.03, "recovery_delta": -0.3,
            "proxy_delta": 10.0, "outcome_delta": -10.0,
        })
        ev3 = shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armA", "entry_id": "armA", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:10:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01, "recovery_delta": 0.4,
        })
        # Same series across adjacent window w2 -> seam_drift!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armA", "entry_id": "armA", "units": "bytes", "metric_direction": "max",
            "window_id": "w2", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:15:00Z", "observation_status": "measured",
            "primary_value": 250.0,
        })
        # Second arm in w1/p1/bytes/max: trails armA at 10:00 (80<100), overtakes at 10:12 (150>100) -> rank_reversal!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armB", "entry_id": "armB", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:01:00Z", "observation_status": "measured",
            "primary_value": 80.0, "hard_fail": True,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armB", "entry_id": "armB", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:12:00Z", "observation_status": "measured",
            "primary_value": 150.0,
        })
        # Second failing arm in w1/p1 -> correlated_multi_arm_failure!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "armC", "entry_id": "armC", "units": "bytes", "metric_direction": "max",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:02:00Z", "observation_status": "invalid",
            "hard_fail": True,
        })

        meters, signals = shape_radio.detect_shapes_for_division(self.store, "demo-proj", "div-1",
                                                                 shape_radio.get_config(self.store, "demo-proj"))
        fired = {s["shape_kind"] for s in signals}
        self.assertEqual(fired, set(shape_radio.SHAPE_KINDS))

        # Explicit retraction removes ev2 from active triggers while preserving it in audit history!
        upd = shape_radio.update_evidence_record(self.store, "demo-proj", ev2["id"], {
            "resolution_status": "RETRACTED", "resolution_note": "sensor glitch",
            "later_outcome_ref": "att-outcome-99", "later_outcome": {"verified": True},
        })
        self.assertEqual(upd["resolution_status"], "RETRACTED")
        self.assertEqual(upd["later_outcome_ref"], "att-outcome-99")
        active_list = shape_radio.list_evidence_records(self.store, "demo-proj", include_retracted=False)
        all_list = shape_radio.list_evidence_records(self.store, "demo-proj", include_retracted=True)
        self.assertNotIn(ev2["id"], [e["id"] for e in active_list])
        self.assertIn(ev2["id"], [e["id"] for e in all_list])
        # Without ev2, cost_vs_error_divergence & proxy_vs_outcome_disagreement no longer fire!
        _, sigs_after = shape_radio.detect_shapes_for_division(self.store, "demo-proj", "div-1",
                                                               shape_radio.get_config(self.store, "demo-proj"))
        fired_after = {s["shape_kind"] for s in sigs_after}
        self.assertNotIn("cost_vs_error_divergence", fired_after)
        self.assertNotIn("proxy_vs_outcome_disagreement", fired_after)

    def test_s3b_negative_cross_source_mixed_unit_and_cross_window_zero_false_pairs(self):
        _seed_div(self.store, direction="min", metric="bytes")
        cfg = shape_radio.get_config(self.store, "demo-proj")

        # 1. Different source_id -> MUST produce 0 false pairs!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "entry_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "source-ALPHA",
            "observed_at": "2026-12-30T10:00:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01, "recovery_delta": 1.0,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "entry_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w2", "phase_id": "p1", "source_id": "source-BETA",
            "observed_at": "2026-12-30T10:05:00Z", "observation_status": "measured",
            "primary_value": 250.0, "cost_or_size": 250.0, "error_value": 0.50, "recovery_delta": -1.0,
        })
        # 2. Mixed units (bytes vs bpt) on same source & window -> MUST produce 0 false pairs!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s2", "entry_id": "armX", "units": "bytes", "metric_direction": "min",
            "window_id": "w9", "phase_id": "p1", "source_id": "source-GAMMA",
            "observed_at": "2026-12-30T11:00:00Z", "observation_status": "measured",
            "primary_value": 500.0, "cost_or_size": 500.0, "error_value": 0.01, "recovery_delta": 0.5,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s2", "entry_id": "armY", "units": "bpt", "metric_direction": "min",
            "window_id": "w9", "phase_id": "p1", "source_id": "source-GAMMA",
            "observed_at": "2026-12-30T11:05:00Z", "observation_status": "measured",
            "primary_value": 1.2, "cost_or_size": 1.2, "error_value": 0.40, "recovery_delta": -0.5,
        })
        # 3. Different window_id on same series/source/unit -> MUST NOT pair for cost_vs_error or recovery!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s3", "entry_id": "s3", "units": "bytes", "metric_direction": "min",
            "window_id": "winA", "phase_id": "p1", "source_id": "src-same",
            "observed_at": "2026-12-30T12:00:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01, "recovery_delta": 0.5,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s3", "entry_id": "s3", "units": "bytes", "metric_direction": "min",
            "window_id": "winB", "phase_id": "p1", "source_id": "src-same",
            "observed_at": "2026-12-30T12:05:00Z", "observation_status": "measured",
            "primary_value": 100.5, "cost_or_size": 200.0, "error_value": 0.40, "recovery_delta": -0.5,
        })

        meters, signals = shape_radio.detect_shapes_for_division(self.store, "demo-proj", "div-1", cfg)
        by_k = {m["shape_kind"]: m for m in meters}
        self.assertEqual(signals, [], f"expected 0 false signals, got {signals}")
        self.assertEqual(by_k["cost_vs_error_divergence"]["measured_vs_unknown"]["measured"]["matched_adjacent_pairs"], 0)
        self.assertEqual(by_k["recovery_shape_shift"]["measured_vs_unknown"]["measured"]["matched_adjacent_pairs"], 0)
        self.assertEqual(by_k["rank_reversal"]["measured_vs_unknown"]["measured"]["max_distinct_arms_in_matched_cohort"], 1)

    def test_s4_dedupe_cooldown_meter_vs_nudge_separation_and_zero_unblinding(self):
        # Verify shape_radio source code has zero references to blind_review SQL tables!
        src = inspect.getsource(shape_radio)
        self.assertNotIn("blind_review_legs", src)
        self.assertNotIn("blind_review_trios", src)
        self.assertNotIn("seal_map_json", src)

        _seed_div(self.store)
        shape_radio.set_config(self.store, "demo-proj", {"enabled": True, "cooldown_minutes": 60.0})
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:00:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:05:00Z", "observation_status": "measured",
            "primary_value": 120.0, "cost_or_size": 120.0, "error_value": 0.05,
        })

        t0 = 1_700_000_000.0
        r1 = shape_radio.tick(self.hub, project="demo-proj", now_s=t0)
        self.assertEqual(len(r1["results"][0]["emitted"]), 1)

        # Second tick immediately -> deduped, while durable meter_state remains populated & distinct from nudge_state!
        r2 = shape_radio.tick(self.hub, project="demo-proj", now_s=t0 + 60.0)
        self.assertEqual(r2["results"][0]["emitted"], [])
        self.assertEqual(r2["results"][0]["suppressed"][0]["reason"], "duplicate_fingerprint")

        # New basement signal within cooldown -> suppressed by seat_cooldown!
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-30T10:10:00Z", "observation_status": "measured",
            "primary_value": 150.0, "cost_or_size": 150.0, "error_value": 0.10,
        })
        r3 = shape_radio.tick(self.hub, project="demo-proj", now_s=t0 + 120.0)
        self.assertEqual(r3["results"][0]["suppressed"][0]["reason"], "seat_cooldown")

        sv = shape_radio.status_view(self.hub, "demo-proj")
        self.assertIn("meter_state", sv)
        self.assertIn("nudge_state", sv)
        self.assertIn("pairing_schema", sv)
        self.assertEqual(sv["meter_state"]["count"], 8)
        self.assertEqual(sv["nudge_state"]["open_count"], 1)

        # Resolve nudge with later_outcome linkage
        nid = sv["nudge_state"]["items"][0]["id"]
        dec = shape_radio.decide_nudge(self.store, "demo-proj", nid, "resolve",
                                       note="confirmed fixed", later_outcome_ref="job-123",
                                       later_outcome={"pass": True})
        self.assertEqual(dec["status"], "RESOLVED")
        self.assertEqual(dec["later_outcome_ref"], "job-123")

    def test_s5_dst_aware_nightly_sleep_caps_halt_restart_revert_and_raw_obs_wakeup_brief(self):
        _seed_div(self.store)
        shape_radio.set_config(self.store, "demo-proj", {
            "enabled": True, "max_overnight_nudges": 2,
            "max_overnight_review_tokens": 50000, "max_overnight_local_jobs": 1,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-31T07:50:00Z", "observation_status": "measured",
            "primary_value": 100.0, "cost_or_size": 100.0, "error_value": 0.01,
        })
        shape_radio.add_evidence_record(self.store, "demo-proj", {
            "division": "div-1", "series_id": "s1", "units": "bytes", "metric_direction": "min",
            "window_id": "w1", "phase_id": "p1", "source_id": "src1",
            "observed_at": "2026-12-31T07:55:00Z", "observation_status": "measured",
            "primary_value": 130.0, "cost_or_size": 130.0, "error_value": 0.05,
        })

        la = ZoneInfo("America/Los_Angeles")
        # 1. Verify DST-aware ZoneInfo math on BOTH PST night AND Spring-Forward DST night (2027-03-14)!
        pst_start = datetime(2026, 12, 31, 23, 50, tzinfo=la).timestamp()
        in_pst, rev_pst = shape_radio.in_tz_sleep_window("23:45-07:00", "America/Los_Angeles", pst_start)
        self.assertTrue(in_pst)
        rev_pst_local = datetime.fromtimestamp(rev_pst, tz=timezone.utc).astimezone(la)
        self.assertEqual((rev_pst_local.year, rev_pst_local.month, rev_pst_local.day, rev_pst_local.hour, rev_pst_local.minute),
                         (2027, 1, 1, 7, 0))

        # Spring-forward DST night: 2027-03-13 23:50 PST -> 2027-03-14 07:00 PDT (6h10m elapsed, NOT 7h10m!)
        dst_start = datetime(2027, 3, 13, 23, 50, tzinfo=la).timestamp()
        in_dst, rev_dst = shape_radio.in_tz_sleep_window("23:45-07:00", "America/Los_Angeles", dst_start)
        self.assertTrue(in_dst)
        rev_dst_local = datetime.fromtimestamp(rev_dst, tz=timezone.utc).astimezone(la)
        self.assertEqual((rev_dst_local.year, rev_dst_local.month, rev_dst_local.day, rev_dst_local.hour, rev_dst_local.minute),
                         (2027, 3, 14, 7, 0))
        self.assertAlmostEqual((rev_dst - dst_start) / 3600.0, 6.0 + 10.0 / 60.0, places=3)

        # 2. Arm recurring nightly 23:45-07:00 America/Los_Angeles!
        shape_radio.set_sleep_mode(self.hub, "demo-proj", "on", window="23:45-07:00",
                                   tz="America/Los_Angeles", nightly=True, now_s=pst_start)
        r_night = shape_radio.tick(self.hub, project="demo-proj", now_s=pst_start + 60.0)
        self.assertTrue(r_night["results"][0]["sleep"]["active"])
        self.assertEqual(r_night["results"][0]["effective_cooldown_minutes"], 30.0)  # 60 * 0.5 overnight

        # 3. Verify bounded local token & job caps fail-closed
        self.assertTrue(shape_radio.record_sleep_usage(self.store, "demo-proj", review_tokens=30000, local_jobs=1)["ok"])
        self.assertFalse(shape_radio.record_sleep_usage(self.store, "demo-proj", review_tokens=25000)["ok"])
        self.assertFalse(shape_radio.record_sleep_usage(self.store, "demo-proj", local_jobs=1)["ok"])

        # 4. Simulate HUB RESTART overnight, then daytime 07:00 PST tick -> automatic daytime revert + Wake-Up Brief!
        self.store.db.close()
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

        day_7am = datetime(2027, 1, 1, 7, 0, tzinfo=la).timestamp()
        r_day = shape_radio.tick(self.hub, project="demo-proj", now_s=day_7am)
        sl = r_day["results"][0]["sleep"]
        self.assertFalse(sl["active"])
        self.assertTrue(sl["reverted"])
        self.assertEqual(sl["reason"], "daytime_auto_revert")
        self.assertEqual(r_day["results"][0]["effective_cooldown_minutes"], 60.0)  # reverted to daytime!
        # Recurring nightly stays armed for next night!
        self.assertTrue(shape_radio.get_config(self.store, "demo-proj")["sleep_nightly"])

        # Wake-Up Brief MUST preserve raw obs_id + observed_at timestamps separately (no summary-only overwrite!)
        brief = sl["wakeup_brief"]
        self.assertTrue(brief["preserves_raw_observations"])
        self.assertFalse(brief["paid_spend_allowed"])
        self.assertGreaterEqual(brief["unresolved_count"], 1)
        self.assertGreaterEqual(len(brief["raw_observation_ledger"]), 2)
        item0 = brief["unresolved_items"][0]
        self.assertTrue(item0["smallest_discriminating_check"])
        self.assertGreaterEqual(len(item0["raw_observations"]), 2)
        self.assertTrue(item0["raw_observations"][0]["obs_id"].startswith("obs-"))
        self.assertEqual(item0["raw_observations"][0]["observed_at"], "2026-12-31T07:50:00Z")
        self.assertEqual(item0["raw_observations"][0]["window_id"], "w1")
        self.assertEqual(item0["raw_observations"][0]["phase_id"], "p1")
        self.assertEqual(item0["raw_observations"][0]["source_id"], "src1")

        # 5. Next night at 23:45 PST re-arms automatically, and HALT pauses immediately!
        next_night = datetime(2027, 1, 1, 23, 50, tzinfo=la).timestamp()
        r_n2 = shape_radio.tick(self.hub, project="demo-proj", now_s=next_night)
        self.assertTrue(r_n2["results"][0]["sleep"]["active"])
        halt_p = os.path.join(self.store.state_dir, "HALT")
        with open(halt_p, "w") as f:
            f.write("halt\n")
        try:
            r_halt = shape_radio.tick(self.hub, project="demo-proj", now_s=next_night + 60.0)
            self.assertFalse(r_halt["results"][0]["sleep"]["active"])
            self.assertEqual(r_halt["results"][0]["sleep"]["reason"], "fleet_halt")
        finally:
            os.unlink(halt_p)

    def test_s6_barrier_routes_and_league_tick_hook(self):
        for method, path in (
            ("GET", "/api/projects/proj-alpha/radio"),
            ("GET", "/api/projects/proj-alpha/radio/wakeup"),
            ("GET", "/api/projects/proj-alpha/radio/evidence"),
            ("POST", "/api/projects/proj-alpha/radio/dry-run"),
            ("POST", "/api/projects/proj-alpha/radio/config"),
            ("POST", "/api/projects/proj-alpha/radio/sleep"),
            ("POST", "/api/projects/proj-alpha/radio/evidence"),
            ("POST", "/api/projects/proj-alpha/radio/evidence/srevd-1/update"),
            ("POST", "/api/projects/proj-alpha/radio/nudges/srn-1/ack"),
            ("POST", "/api/projects/proj-alpha/radio/nudges/srn-1/retract"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"blocked: {method} {path}")

        _seed_div(self.store, project="proj-alpha", division="div-x")
        out = league.tick(self.hub, project="proj-alpha", dry_run=True)
        self.assertIn("shape_radio", out)
        self.assertEqual(out["shape_radio"]["schema"], "sb_shape_radio_v1")
        self.assertFalse(out["shape_radio"]["results"][0]["enabled"])


if __name__ == "__main__":
    unittest.main()
