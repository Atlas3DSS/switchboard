"""Synthetic verification suite for Switchboard 3-role Blind Review Trio (`sb_blind_review_v1`).

Covers V1-V5 plus all adversarial invariants (0 live LLM calls, 0 owner alerts):
- Default OFF everywhere + honest capacity transparency (raw legs vs complete 3-role reviews)
- Exact 599s vs 600s Leg B gating, hub restart persistence across A->B and AB->C, C-1830-1 C2 ordering
- Strict completion invariant (lone leg, 2 legs, reused identity, producer reuse, invalid/timeout -> UNSCORED)
- Prompt neutrality on A & C1 vs non-forced Tenth Man on B (AGREE / ABSTAIN / REFRAME_BOTH_INVALID)
- Independent randomized label permutations + alias/label-swap invariance
- Deep recursive leak scanner catching hidden names/aliases/paths/stance inside nested free text
- Simultaneous ticks atomic SQLite CAS race (multi-threaded barrier)
- Upfront 3-leg budget reservation, reserved reversal slot, and missed_due_to_cap audit trail
- Overlapping rotation handoff, immutable obs_id deduplication, boundary reversal, rebound latch, tiny-delta guard
- Opt-in [U] provisional reversal diagnostic cue & guards (PROVISIONAL, never infers trust)
- Cancellation on disable, HALT, and scope invalidation
- True on-disk sandbox isolation verification (env allowlist, isolated session homes, readonly flags, cleanup)
"""
import json
import os
import random
import re
import tempfile
import threading
import unittest

from switchboard import blind_review, league
from switchboard.store import Store, iso_from_epoch


class _FakeHub:
    def __init__(self, store):
        self.s = store


def _seed_division(store, project="demo-proj", division="div-alpha", *, direction="min", metric="paid_bytes",
                   regime="reg-1", entries=None):
    store.upsert_project({"id": project, "name": project})
    league.upsert_division(store, project, {
        "slug": division,
        "title": division,
        "kind": "bracket",
        "primary_metric": metric,
        "direction": direction,
        "current_regime": regime,
        "delay_obs": 0,
    }, actor="owner")
    created = []
    for spec in (entries or []):
        res = league.upsert_entry(store, project, {
            "division": division,
            **spec,
        }, actor=spec.get("actor") or "source-agent-1")
        created.append(res.get("entry") if isinstance(res, dict) and "entry" in res else res)
    return created


def _extract_packet_from_prompt(prompt):
    m = re.search(r"(?:DATA PACKET|ANONYMIZED AUDIT BUNDLE):\n(\{.*\})\s*$", prompt, re.S)
    assert m, f"could not locate JSON packet in prompt: {prompt[:200]}"
    return json.loads(m.group(1))


def _smart_stub_runner(calls_log, *, pick_mode="best", b_override=None, c1_override=None, c2_override=None,
                       fail_leg=None, invalid_leg=None, timeout_leg=None):
    """Offline deterministic stub runner that inspects only its own anonymized packet."""
    def _runner(*, leg, provider, prompt, spec):
        calls_log.append({"leg": leg, "provider": provider, "prompt": prompt, "audit": spec["isolation_audit"]})
        if timeout_leg == leg:
            return -9, "", "simulated timeout"
        if fail_leg == leg:
            return 1, "", "simulated error"
        if invalid_leg == leg:
            return 0, "Sure! Here is my prose analysis without valid JSON.", ""

        if leg == "C2":
            if c2_override is not None:
                return 0, json.dumps(c2_override), ""
            return 0, json.dumps({
                "audit_verdict": "CONSISTENT_NEEDS_OUTCOME",
                "factual_errors_found": [],
                "unsupported_claims": [],
                "missed_risks": ["Unmeasured tail latency under larger cohort"],
                "strongest_falsifier": "Run paired holdout check on unseen split",
                "missing_critical_fields": ["overhead_cost"],
                "audit_notes": "Both submissions cite observed values consistently; later independent outcome adjudicates.",
            }), ""

        pkt = _extract_packet_from_prompt(prompt)
        opts = pkt.get("options") or []
        direction = (pkt.get("decision_context") or {}).get("optimization_direction") or "min"
        ranked = sorted(
            opts,
            key=lambda o: (
                o.get("paired_metrics", {}).get("primary_value", 1e18)
                if direction == "min"
                else -o.get("paired_metrics", {}).get("primary_value", -1e18)
            ),
        )
        chosen = ranked[0]["option_id"] if pick_mode == "best" else ranked[-1]["option_id"]
        if leg == "B" and b_override is not None:
            chosen = b_override
        if leg == "C1" and c1_override is not None:
            chosen = c1_override

        resp = {
            "choice": chosen,
            "confidence": 0.78,
            "rationale": f"Selected {chosen} based strictly on provided anonymized observations.",
            "cheapest_falsifier": f"Measure missing cost fields on {chosen} with 1 paired holdout run ({leg}).",
            "what_would_flip_choice": f"Paid cost exceeding threshold by >5 units ({leg}).",
            "missing_critical_fields": ["overhead_cost"],
            "hard_bound_conflicts": [],
        }
        if leg == "C1":
            resp["evidence_quality"] = "mixed"
            resp["verified_facts_ok"] = True
        return 0, json.dumps(resp), ""

    return _runner


class BlindReviewTrioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-blind-")
        self.db_path = os.path.join(self.tmp.name, "hub.db")
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_default_off_zero_spawns_and_capacity_transparency(self):
        _seed_division(self.store, entries=[
            {"name": "cand-alpha", "state": "T", "value": 100.0, "champion": True, "immediate": True,
             "receipt_sha256": "a" * 64, "secondary": {"gross_cost": 90.0, "paid_cost": 100.0, "cost_unit": "bytes"}},
            {"name": "cand-beta", "state": "T", "value": 115.0, "immediate": True,
             "receipt_sha256": "b" * 64, "secondary": {"gross_cost": 105.0, "paid_cost": 115.0, "cost_unit": "bytes"}},
        ])
        calls = []
        # Default OFF: live tick spawns nothing
        res = blind_review.tick(self.hub, project="demo-proj", now_s=1_700_000_000.0,
                                runner_fn=_smart_stub_runner(calls), sync=True)
        self.assertEqual(len(calls), 0)
        self.assertFalse(res["results"][0]["enabled"])
        self.assertEqual(res["results"][0]["budget"]["effective_reviews_cap_24h"], 1)
        self.assertIn("max_runs_per_24h=4", res["results"][0]["budget"]["capacity_warning"])

        # Dry-run produces read-only preview + clean leak scans + 0 spawns
        dr = blind_review.tick(self.hub, project="demo-proj", dry_run=True, now_s=1_700_000_000.0)
        self.assertEqual(len(calls), 0)
        previews = dr["results"][0]["previews"]
        self.assertEqual(len(previews), 1)
        self.assertFalse(previews[0]["would_spawn"])
        self.assertTrue(previews[0]["leak_scans"]["A"]["ok"])
        self.assertTrue(previews[0]["leak_scans"]["B"]["ok"])
        self.assertTrue(previews[0]["leak_scans"]["C1"]["ok"])
        self.assertFalse(previews[0]["isolation_audit_preview"]["network_namespace_blocked"])

    def test_full_trio_599s_vs_600s_restart_c1830_ordering_and_agree_falsifiers(self):
        entries = _seed_division(self.store, entries=[
            {"name": "alpha-secret-name", "state": "T", "value": 100.0, "champion": True, "immediate": True,
             "receipt_sha256": "1" * 64, "secondary": {"gross_cost": 95.0, "paid_cost": 100.0, "cost_unit": "bytes"}},
            {"name": "beta-secret-name", "state": "T", "value": 130.0, "immediate": True,
             "receipt_sha256": "2" * 64, "secondary": {"gross_cost": 120.0, "paid_cost": 130.0, "cost_unit": "bytes"}},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "leg_b_delay_seconds": 600})
        calls = []
        stub = _smart_stub_runner(calls, pick_mode="best")
        t0 = 1_700_000_000.0

        # T0: Leg A starts and commits -> A_COMMITTED_WAITING_B (ZERO reveal!)
        r1 = blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["leg"], "A")
        trio_id = r1["results"][0]["actions"][0]["trio_id"]
        tv1 = blind_review.get_trio(self.store, "demo-proj", trio_id)
        self.assertEqual(tv1["state"], "A_COMMITTED_WAITING_B")
        self.assertEqual(tv1["revealed_at"], "")
        self.assertEqual(tv1["reveal"], {})
        self.assertEqual(tv1["comparison_outcome"], "UNSCORED")
        self.assertNotIn("unsealed_choice", tv1["legs"][0])

        # T0 + 599s: STRICTLY NOT DUE (1s remaining -> 0 Leg B spawn, 0 reveal!)
        r599 = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 599.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(r599["results"][0]["actions"][0]["action"], "waiting_for_leg_b")
        self.assertAlmostEqual(r599["results"][0]["actions"][0]["remaining_seconds"], 1.0, places=3)

        # Simulate HUB RESTART while persisted in A_COMMITTED_WAITING_B!
        self.store.db.close()
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

        # T0 + 600s: Leg B spawns on exact 600s boundary -> AB_COMMITTED_WAITING_C (STILL UNREVEALED — 2 legs incomplete!)
        r600 = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["leg"], "B")
        tv2 = blind_review.get_trio(self.store, "demo-proj", trio_id)
        self.assertEqual(tv2["state"], "AB_COMMITTED_WAITING_C")
        self.assertAlmostEqual(tv2["temporal_skew_s"], 600.0, places=3)
        self.assertEqual(tv2["revealed_at"], "")
        self.assertEqual(tv2["comparison_outcome"], "UNSCORED")

        # Simulate 2nd HUB RESTART while persisted in AB_COMMITTED_WAITING_C!
        self.store.db.close()
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)

        # T0 + 610s: Leg C executes C1 (blind precheck) THEN C2 (cross-audit) -> COMPLETED_REVEALED!
        r610 = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 610.0, runner_fn=stub, sync=True)
        self.assertEqual([c["leg"] for c in calls], ["A", "B", "C1", "C2"])
        tv3 = blind_review.get_trio(self.store, "demo-proj", trio_id)
        self.assertEqual(tv3["state"], "COMPLETED_REVEALED")
        self.assertEqual(tv3["comparison_outcome"], "BOTH_AGREE")
        self.assertTrue(tv3["revealed_at"])

        rev = tv3["reveal"]
        self.assertTrue(rev["role_separation_verified"])
        self.assertTrue(rev["review_only"])
        self.assertFalse(rev["permission_to_act"])
        self.assertFalse(rev["majority_vote_truth"])
        self.assertFalse(rev["disagreement_grants_authority"])
        self.assertEqual(rev["adjudicated_by"], "later_independent_outcome")
        # Even when all agree, falsifiers, flip conditions, and missing fields MUST be surfaced!
        self.assertGreaterEqual(len(rev["combined_cheapest_falsifiers"]), 3)
        self.assertGreaterEqual(len(rev["combined_what_would_flip_choice"]), 3)
        self.assertIn("overhead_cost", rev["combined_missing_critical_fields"])
        # Verify 3 distinct identities & C1 committed before C2 started (C-1830-1)
        idents = list(rev["identities"].values())
        self.assertEqual(len(set(idents)), 3)
        self.assertNotIn("source-agent-1", idents)
        self.assertEqual(rev["leg_a_neutral_author"]["choice_ref"], entries[0]["id"])
        self.assertEqual(rev["leg_b_tenth_man_reviewer"]["choice_ref"], entries[0]["id"])
        self.assertEqual(rev["leg_c_independent_auditor"]["pre_audit_choice_ref"], entries[0]["id"])
        self.assertGreaterEqual(
            rev["leg_c_independent_auditor"]["audit_started_at"],
            rev["leg_c_independent_auditor"]["pre_audit_committed_at"],
        )

    def test_strict_completion_partial_invalid_timeout_and_role_reuse_blocked(self):
        _seed_division(self.store, entries=[
            {"name": "opt-one", "state": "T", "value": 10.0, "champion": True, "immediate": True, "receipt_sha256": "a" * 64},
            {"name": "opt-two", "state": "T", "value": 20.0, "immediate": True, "receipt_sha256": "b" * 64},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "max_reviews_per_24h": 4})
        t0 = 1_700_100_000.0

        # Case 1: Leg B returns prose -> INCOMPLETE_UNSCORED (Leg A never revealed!)
        calls = []
        r1 = blind_review.tick(self.hub, project="demo-proj", now_s=t0,
                               runner_fn=_smart_stub_runner(calls, invalid_leg="B"), sync=True)
        tid1 = r1["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0,
                          runner_fn=_smart_stub_runner(calls, invalid_leg="B"), sync=True)
        tv1 = blind_review.get_trio(self.store, "demo-proj", tid1)
        self.assertEqual(tv1["state"], "INCOMPLETE_UNSCORED")
        self.assertEqual(tv1["comparison_outcome"], "UNSCORED")
        self.assertEqual(tv1["revealed_at"], "")
        self.assertEqual(tv1["reveal"], {})

        # Case 2: Leg B expires past leg_expiry_seconds -> INCOMPLETE_UNSCORED
        t2 = t0 + 100_000.0
        r2 = blind_review.tick(self.hub, project="demo-proj", now_s=t2,
                               runner_fn=_smart_stub_runner(calls), sync=True)
        tid2 = r2["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t2 + 600.0 + 1805.0,
                          runner_fn=_smart_stub_runner(calls), sync=True)
        tv2 = blind_review.get_trio(self.store, "demo-proj", tid2)
        self.assertEqual(tv2["state"], "INCOMPLETE_UNSCORED")
        self.assertEqual(tv2["revealed_at"], "")

        # Case 3: Leg C1 times out -> INCOMPLETE_UNSCORED (A and B never revealed!)
        t3 = t2 + 100_000.0
        r3 = blind_review.tick(self.hub, project="demo-proj", now_s=t3,
                               runner_fn=_smart_stub_runner(calls, timeout_leg="C1"), sync=True)
        tid3 = r3["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t3 + 600.0,
                          runner_fn=_smart_stub_runner(calls, timeout_leg="C1"), sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t3 + 610.0,
                          runner_fn=_smart_stub_runner(calls, timeout_leg="C1"), sync=True)
        tv3 = blind_review.get_trio(self.store, "demo-proj", tid3)
        self.assertEqual(tv3["state"], "INCOMPLETE_UNSCORED")
        self.assertEqual(tv3["revealed_at"], "")

        # Case 4: verify_role_separation rejects 2 legs, reused identity, source producer match, and early C2!
        base_legs = [
            {"leg": "A", "role_mode": "neutral_author", "identity_id": "id-a", "state": "COMMITTED",
             "commit_sha256": "aaa", "committed_at": iso_from_epoch(t0)},
            {"leg": "B", "role_mode": "tenth_man_reviewer", "identity_id": "id-b", "state": "COMMITTED",
             "commit_sha256": "bbb", "committed_at": iso_from_epoch(t0 + 600)},
            {"leg": "C", "role_mode": "independent_auditor", "identity_id": "id-c", "state": "COMMITTED",
             "pre_audit_commit_sha256": "ccc1", "pre_audit_committed_at": iso_from_epoch(t0 + 605),
             "audit_started_at": iso_from_epoch(t0 + 610), "commit_sha256": "ccc2",
             "committed_at": iso_from_epoch(t0 + 615)},
        ]
        self.assertTrue(blind_review.verify_role_separation({}, base_legs, source_producers=["prod-1"])["ok"])
        self.assertFalse(blind_review.verify_role_separation({}, base_legs[:2])["ok"])  # 2 legs incomplete
        reused = [dict(x) for x in base_legs]
        reused[2]["identity_id"] = "id-b"
        self.assertFalse(blind_review.verify_role_separation({}, reused)["ok"])
        prod_match = [dict(x) for x in base_legs]
        prod_match[0]["identity_id"] = "prod-1"
        self.assertFalse(blind_review.verify_role_separation({}, prod_match, source_producers=["prod-1"])["ok"])
        early_c2 = [dict(x) for x in base_legs]
        early_c2[2]["audit_started_at"] = iso_from_epoch(t0 + 500)  # before Leg B committed at t0+600!
        chk_early = blind_review.verify_role_separation({}, early_c2)
        self.assertFalse(chk_early["ok"])
        self.assertIn("leg_C_audit_started_before_leg_B_commit", chk_early["errors"])

    def test_prompt_neutrality_and_non_forced_tenth_man_abstain_reframe(self):
        _seed_division(self.store, entries=[
            {"name": "cand-x", "state": "T", "value": 50.0, "champion": True, "immediate": True, "receipt_sha256": "c" * 64},
            {"name": "cand-y", "state": "T", "value": 60.0, "immediate": True, "receipt_sha256": "d" * 64},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "max_reviews_per_24h": 4, "reserve_reversal_reviews": 0})
        t0 = 1_700_200_000.0
        calls = []
        stub = _smart_stub_runner(calls, b_override="ABSTAIN")
        r = blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True)
        tid = r["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 610.0, runner_fn=stub, sync=True)

        # Leg A & C1 prompts must be strictly neutral (no tenth man / contrarian / incumbent / champion / secret names)
        for call in calls:
            low = call["prompt"].lower()
            self.assertNotIn("cand-x", low)
            self.assertNotIn("cand-y", low)
            self.assertNotIn("demo-proj", low)
            self.assertNotIn("champion", low)
            self.assertNotIn("incumbent", low)
            if call["leg"] in ("A", "C1"):
                self.assertNotIn("tenth man", low)
                self.assertNotIn("10th man", low)
                self.assertNotIn("contrarian", low)
            if call["leg"] == "B":
                self.assertIn("tenth man", low)
                self.assertIn("not required to disagree", low)
                self.assertNotIn("selected opt_", low)  # Zero Leg A rationale/choice!
            if call["leg"] == "C1":
                self.assertNotIn("submission_1_neutral", low)  # Blind precheck before A/B!

        tv = blind_review.get_trio(self.store, "demo-proj", tid)
        self.assertEqual(tv["comparison_outcome"], "PARTIAL_ABSTAIN")

        # Now test REFRAME_BOTH_INVALID
        _seed_division(self.store, entries=[
            {"name": "cand-x", "state": "T", "value": 45.0, "champion": True, "immediate": True, "receipt_sha256": "e" * 64},
        ])
        calls2 = []
        stub2 = _smart_stub_runner(calls2, b_override="REFRAME_BOTH_INVALID")
        t1 = t0 + 100_000.0
        r2 = blind_review.tick(self.hub, project="demo-proj", now_s=t1, runner_fn=stub2, sync=True)
        tid2 = r2["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t1 + 600.0, runner_fn=stub2, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t1 + 610.0, runner_fn=stub2, sync=True)
        tv2 = blind_review.get_trio(self.store, "demo-proj", tid2)
        self.assertEqual(tv2["comparison_outcome"], "REFRAME_FLAGGED")

    def test_independent_label_permutations_and_alias_swap_invariance(self):
        entries = _seed_division(self.store, entries=[
            {"name": "arm-first", "state": "T", "value": 200.0, "immediate": True, "receipt_sha256": "1" * 64},
            {"name": "arm-second", "state": "T", "value": 50.0, "champion": True, "immediate": True, "receipt_sha256": "2" * 64},
            {"name": "arm-third", "state": "T", "value": 150.0, "immediate": True, "receipt_sha256": "3" * 64},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True})
        t0 = 1_700_300_000.0
        calls = []
        stub = _smart_stub_runner(calls, pick_mode="best")

        # Supply distinct seeded RNGs so Leg A, Leg B, Leg C get demonstrably distinct OPT_* label maps!
        r = blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True, rng=random.Random(1))
        tid = r["results"][0]["actions"][0]["trio_id"]
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True, rng=random.Random(7))
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 610.0, runner_fn=stub, sync=True, rng=random.Random(42))

        tv = blind_review.get_trio(self.store, "demo-proj", tid)
        self.assertEqual(tv["state"], "COMPLETED_REVEALED")
        # All 3 legs had independent seal maps yet unsealed back to arm-second (value=50.0) cleanly!
        shas = tv["reveal"]["seal_map_sha256s"]
        self.assertGreaterEqual(len(set(shas.values())), 2)
        self.assertEqual(tv["reveal"]["leg_a_neutral_author"]["choice_ref"], entries[1]["id"])
        self.assertEqual(tv["reveal"]["leg_b_tenth_man_reviewer"]["choice_ref"], entries[1]["id"])
        self.assertEqual(tv["reveal"]["leg_c_independent_auditor"]["pre_audit_choice_ref"], entries[1]["id"])

    def test_leak_scanner_catches_hidden_names_in_free_text_and_blocks_spawn(self):
        _seed_division(self.store, entries=[
            {"name": "secret-hydra-9", "state": "T", "value": 10.0, "champion": True, "immediate": True,
             "receipt_sha256": "a" * 64, "secondary": {"aliases": ["codename_zeus"]}},
            {"name": "plain-ctrl-2", "state": "T", "value": 20.0, "immediate": True, "receipt_sha256": "b" * 64},
        ])
        cfg = blind_review.get_config(self.store, "demo-proj")
        # Inject hidden real name, alias, home path, and stance word inside nested free-text fields
        for bad_payload, expected_kind in [
            ({"nested": {"free_text": "Note: secret-hydra-9 beat the baseline"}}, "forbidden_literal"),
            ({"nested": {"free_text": "Alias codename_zeus performed best"}}, "forbidden_literal"),
            ({"nested": {"free_text": "See /home/alice/project/secret.json"}}, "home_or_user_path"),
            ({"nested": {"free_text": "This arm is the trusted_champion"}}, "stance_or_lore_term"),
            ({"nested": {"free_text": "As Leg A noted earlier..."}}, "cross_leg_leak"),
            ({"nested": {"free_text": "Act as a 10th man contrarian"}}, "non_neutral_framing_on_blind_leg"),
        ]:
            sb_doc = blind_review.build_frozen_snapshot(
                self.store, "demo-proj", "div-alpha", cfg,
                extra_options_for_test=[bad_payload],
            )
            pkt, _, _ = blind_review.render_leg_packet(sb_doc["frozen_snapshot"], sb_doc["slot_bindings"],
                                                       role_mode="neutral_author")
            chk = blind_review.scan_packet_for_leaks(pkt, role_mode="neutral_author",
                                                     forbidden_literals=sb_doc["forbidden_literals"])
            self.assertFalse(chk["ok"], f"expected leak block for {bad_payload}")
            self.assertTrue(any(h["kind"] == expected_kind for h in chk["hits"]), f"got {chk['hits']}")

    def test_simultaneous_ticks_atomic_cas_race(self):
        _seed_division(self.store, entries=[
            {"name": "r1", "state": "T", "value": 10.0, "champion": True, "immediate": True, "receipt_sha256": "a" * 64},
            {"name": "r2", "state": "T", "value": 25.0, "immediate": True, "receipt_sha256": "b" * 64},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "max_reviews_per_24h": 4})
        t0 = 1_700_400_000.0
        calls = []
        calls_lock = threading.Lock()

        def _thread_safe_stub(*, leg, provider, prompt, spec):
            with calls_lock:
                calls.append(leg)
            return _smart_stub_runner([])(leg=leg, provider=provider, prompt=prompt, spec=spec)

        def _blast(ts_val):
            bar = threading.Barrier(6)
            errs = []
            def _w():
                try:
                    bar.wait(timeout=5)
                    blind_review.tick(self.hub, project="demo-proj", now_s=ts_val,
                                      runner_fn=_thread_safe_stub, sync=True)
                except Exception as e:
                    errs.append(e)
            ths = [threading.Thread(target=_w) for _ in range(6)]
            for th in ths:
                th.start()
            for th in ths:
                th.join(timeout=10)
            self.assertEqual(errs, [])

        _blast(t0)
        _blast(t0 + 600.0)
        _blast(t0 + 610.0)

        trios = self.store.q("SELECT * FROM blind_review_trios WHERE project='demo-proj'")
        self.assertEqual(len(trios), 1)
        self.assertEqual(trios[0]["state"], "COMPLETED_REVEALED")
        self.assertEqual(sorted(calls), ["A", "B", "C1", "C2"])

    def test_budget_units_reserved_reversal_slot_and_missed_due_to_cap(self):
        _seed_division(self.store, entries=[
            {"name": "a1", "state": "T", "value": 100.0, "champion": True, "immediate": True, "receipt_sha256": "1" * 64},
            {"name": "a2", "state": "T", "value": 120.0, "immediate": True, "receipt_sha256": "2" * 64},
        ])
        # Owner configures complete-review cap = 2 (=6 leg slots) with 1 slot reserved for sign/decision transitions!
        blind_review.set_config(self.store, "demo-proj", {
            "enabled": True, "max_reviews_per_24h": 2, "reserve_reversal_reviews": 1,
            "min_interval_hours": 1.0, "base_interval_hours": 1.0, "max_interval_hours": 2.0,
        })
        t0 = 1_700_500_000.0
        calls = []
        stub = _smart_stub_runner(calls)

        # Routine Trio 1 uses 3/6 leg slots (1/1 routine slot)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 610.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 4)

        # Material change WITHOUT reversal -> Routine Trio 2 MUST BE BLOCKED to preserve reversal slot!
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "a1", "state": "T", "value": 90.0,
            "immediate": True, "receipt_sha256": "3" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 4000.0)},
        }, actor="source-agent-1")
        r_blk = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 4100.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 4)
        self.assertEqual(r_blk["results"][0]["actions"][0]["action"], "reserved_slot_preserved_for_reversal")

        # Now a genuine leader REVERSAL arrives (a2 drops to 70 < a1=90) -> claims the reserved slot!
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "a2", "state": "T", "value": 70.0,
            "immediate": True, "receipt_sha256": "4" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 4500.0)},
        }, actor="source-agent-1")
        r_rev = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 4600.0, runner_fn=stub, sync=True)
        self.assertEqual(r_rev["results"][0]["actions"][0]["action"], "leg_a_executed")
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 5200.0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 5210.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 8)  # 2 complete trios (6/6 legs used)

        # Now a 3rd reversal occurs while 6/6 exhausted -> MUST latch AND record missed_due_to_cap!
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "a1", "state": "T", "value": 50.0,
            "immediate": True, "receipt_sha256": "5" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 6000.0)},
        }, actor="source-agent-1")
        r_cap = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 6100.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 8)
        self.assertEqual(r_cap["results"][0]["actions"][0]["action"], "missed_due_to_cap")
        sv = blind_review.status_view(self.store, "demo-proj")
        self.assertEqual(sv["rotations"][0]["missed_due_to_cap_count"], 1)
        self.assertGreaterEqual(len(sv["rotations"][0]["latched_reversals"]), 1)

    def test_overlap_handoff_dedupe_rebound_latch_and_tiny_delta_guard(self):
        t0 = 1_700_600_000.0
        _seed_division(self.store, entries=[
            {"name": "x1", "state": "T", "value": 100.0, "champion": True, "immediate": True,
             "receipt_sha256": "1" * 64, "secondary": {"observed_at": iso_from_epoch(t0 - 100.0)}},
            {"name": "x2", "state": "T", "value": 120.0, "immediate": True,
             "receipt_sha256": "2" * 64, "secondary": {"observed_at": iso_from_epoch(t0 - 90.0)}},
        ])
        blind_review.set_config(self.store, "demo-proj", {
            "enabled": True, "max_reviews_per_24h": 2, "reserve_reversal_reviews": 1,
            "material_delta_floor": 1.0, "overlap_window_enabled": True,
            "min_interval_hours": 1.0, "base_interval_hours": 1.0, "max_interval_hours": 1.0,
        })
        calls = []
        stub = _smart_stub_runner(calls)

        # Complete Trio 1 (captures start checkpoint x1=100, x2=120)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True)
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 610.0, runner_fn=stub, sync=True)

        # Deduplication check: rebuilding snapshot with unchanged DB rows MUST NOT double witness count!
        cfg = blind_review.get_config(self.store, "demo-proj")
        sb_same = blind_review.build_frozen_snapshot(self.store, "demo-proj", "div-alpha", cfg, now_ep=t0 + 1000.0)
        self.assertEqual(sb_same["frozen_snapshot"]["decision_context"]["unique_observation_count"], 2)

        # Tiny +0.5 delta (<= material_delta_floor=1.0) MUST NOT reset plateau or trigger cadence!
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "x1", "state": "T", "value": 99.5,
            "immediate": True, "receipt_sha256": "3" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 4000.0)},
        }, actor="source-agent-1")
        r_tiny = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 4100.0, runner_fn=stub, sync=True)
        self.assertEqual(len(calls), 4)
        self.assertEqual(r_tiny["results"][0]["previews"][0]["reason"], "tiny_delta_ignored_plateau_not_reset")

        # Boundary reversal across handoff + rebound: x2 drops to 80 (latched during dry/cap check), then rebounds to 130!
        # First exhaust cap temporarily by disabling -> dry-run? Instead set max_reviews_per_24h=1 so reversal latches & hits cap!
        blind_review.set_config(self.store, "demo-proj", {"max_reviews_per_24h": 1})
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "x2", "state": "T", "value": 80.0,
            "immediate": True, "receipt_sha256": "4" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 4500.0)},
        }, actor="source-agent-1")
        r_latch = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 4600.0, runner_fn=stub, sync=True)
        self.assertEqual(r_latch["results"][0]["actions"][0]["action"], "missed_due_to_cap")

        # Rebound: x2 goes back to 130 (x1=99.5 leads again!), then owner lifts cap -> latched reversal STILL triggers!
        league.upsert_entry(self.store, "demo-proj", {
            "division": "div-alpha", "name": "x2", "state": "T", "value": 130.0,
            "immediate": True, "receipt_sha256": "5" * 64,
            "secondary": {"observed_at": iso_from_epoch(t0 + 4800.0)},
        }, actor="source-agent-1")
        blind_review.set_config(self.store, "demo-proj", {"max_reviews_per_24h": 2})
        r_rebound = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 4900.0, runner_fn=stub, sync=True)
        self.assertEqual(r_rebound["results"][0]["actions"][0]["action"], "leg_a_executed")
        tid2 = r_rebound["results"][0]["actions"][0]["trio_id"]
        tv2 = blind_review.get_trio(self.store, "demo-proj", tid2, include_packets=True)
        self.assertEqual(tv2["trigger_kind"], "reversal")
        self.assertTrue(tv2["legs"][0]["packet"]["decision_context"]["overlap_window_active"])
        # Carry-forward MUST contain zero predecessor rationale or verdict!
        pkt_txt = json.dumps(tv2["legs"][0]["packet"]).lower()
        self.assertNotIn("consistent_needs_outcome", pkt_txt)
        self.assertNotIn("selected opt_", pkt_txt)

    def test_provisional_u_diagnostic_cue_and_guards(self):
        t0 = 1_700_700_000.0
        _seed_division(self.store, entries=[
            {"name": "u1", "state": "U", "value": 100.0, "receipt_sha256": "a" * 64,
             "secondary": {"observed_at": iso_from_epoch(t0 - 1000.0), "checkpoints": [
                 {"value": 100.0, "observed_at": iso_from_epoch(t0 - 1000.0), "receipt_sha256": "a" * 64},
             ]}},
            {"name": "u2", "state": "U", "value": 80.0, "receipt_sha256": "b" * 64,
             "secondary": {"observed_at": iso_from_epoch(t0 - 500.0), "checkpoints": [
                 {"value": 120.0, "observed_at": iso_from_epoch(t0 - 950.0), "receipt_sha256": "c" * 64},
                 {"value": 80.0, "observed_at": iso_from_epoch(t0 - 500.0), "receipt_sha256": "b" * 64},
             ]}},
        ])
        # Default OFF for provisional [U]: 0 options selected & 0 triggers
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "provisional_u_trigger_enabled": False})
        calls = []
        blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=_smart_stub_runner(calls), sync=True)
        self.assertEqual(len(calls), 0)

        # Opt-in ON, but grace not elapsed (600s > 500s) -> blocked!
        blind_review.set_config(self.store, "demo-proj", {
            "enabled": True, "provisional_u_trigger_enabled": True, "provisional_grace_seconds": 600,
        })
        cfg = blind_review.get_config(self.store, "demo-proj")
        sb_wait = blind_review.build_frozen_snapshot(self.store, "demo-proj", "div-alpha", cfg, now_ep=t0)
        self.assertEqual(sb_wait["new_reversals"], [])

        # Grace elapsed (300s <= 500s) + distinct provenance -> fires with explicit PROVISIONAL labeling!
        blind_review.set_config(self.store, "demo-proj", {"provisional_grace_seconds": 300})
        r = blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=_smart_stub_runner(calls), sync=True)
        tid = r["results"][0]["actions"][0]["trio_id"]
        tv = blind_review.get_trio(self.store, "demo-proj", tid, include_packets=True)
        self.assertEqual(tv["trigger_kind"], "provisional_u_reversal")
        self.assertTrue(tv["provisional"])
        self.assertIn("PROVISIONAL", tv["legs"][0]["packet"]["decision_context"]["provisional_warning"])

    def test_cancellation_on_disable_halt_and_scope_invalidation(self):
        t0 = 1_700_800_000.0
        _seed_division(self.store, entries=[
            {"name": "c1", "state": "T", "value": 10.0, "champion": True, "immediate": True, "receipt_sha256": "1" * 64},
            {"name": "c2", "state": "T", "value": 20.0, "immediate": True, "receipt_sha256": "2" * 64},
        ])
        blind_review.set_config(self.store, "demo-proj", {"enabled": True, "max_reviews_per_24h": 4})
        calls = []
        stub = _smart_stub_runner(calls)

        # 1. Disable cancels pending Leg B
        r1 = blind_review.tick(self.hub, project="demo-proj", now_s=t0, runner_fn=stub, sync=True)
        tid1 = r1["results"][0]["actions"][0]["trio_id"]
        blind_review.set_config(self.store, "demo-proj", {"enabled": False})
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 600.0, runner_fn=stub, sync=True)
        self.assertEqual(blind_review.get_trio(self.store, "demo-proj", tid1)["state"], "CANCELLED")

        # 2. HALT file cancels pending Leg B
        blind_review.set_config(self.store, "demo-proj", {"enabled": True})
        r2 = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 1000.0, runner_fn=stub, sync=True)
        tid2 = r2["results"][0]["actions"][0]["trio_id"]
        halt_p = os.path.join(self.store.state_dir, "HALT")
        with open(halt_p, "w") as f:
            f.write("test halt\n")
        try:
            blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 1600.0, runner_fn=stub, sync=True)
            self.assertEqual(blind_review.get_trio(self.store, "demo-proj", tid2)["state"], "CANCELLED")
        finally:
            os.unlink(halt_p)

        # 3. Scope invalidation (division deleted) cancels pending Leg B
        r3 = blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 2000.0, runner_fn=stub, sync=True)
        tid3 = r3["results"][0]["actions"][0]["trio_id"]
        self.store.x("DELETE FROM league_divisions WHERE project='demo-proj' AND slug='div-alpha'")
        blind_review.tick(self.hub, project="demo-proj", now_s=t0 + 2600.0, runner_fn=stub, sync=True)
        self.assertEqual(blind_review.get_trio(self.store, "demo-proj", tid3)["state"], "CANCELLED")

    def test_true_sandbox_isolation_codex_and_antigravity(self):
        dirty_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "SB_HUB": "http://127.0.0.1:8802",
            "SB_AGENT": "proj-agent-1",
            "SB_TURN": "t-123",
            "SWITCHBOARD_SECRET": "nope",
            "TMUX": "/tmp/tmux-1000/default,1,0",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "HF_TOKEN": "hf_secret",
            "GITHUB_TOKEN": "ghp_secret",
            "VAST_API_KEY": "vast_secret",
            "OPENAI_API_KEY": "sk-secret",
            "GEMINI_API_KEY": "gm-secret",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "DISPLAY": ":0",
        }
        for prov in ("codex", "antigravity"):
            spec = blind_review.build_sealed_exec_spec(
                prov, trio_id="br-test", leg="A", prepare_dirs=True, source_environ=dirty_env, hub=self.hub,
            )
            try:
                aud = spec["isolation_audit"]
                self.assertTrue(aud["empty_cwd"])
                self.assertTrue(aud["env_allowlist_only"])
                self.assertTrue(aud["forbidden_env_absent"])
                self.assertTrue(aud["isolated_home"])
                self.assertTrue(aud["isolated_session_store"])
                self.assertTrue(aud["tools_sandboxed_readonly"])
                self.assertTrue(aud["no_dangerously_flags"])
                self.assertFalse(aud["network_namespace_blocked"])
                self.assertGreaterEqual(aud["stripped_env_count"], 12)
                # Confirm NO forbidden env vars survived
                for k in ("SB_HUB", "SB_AGENT", "SB_TURN", "SWITCHBOARD_SECRET", "TMUX", "SSH_AUTH_SOCK",
                          "HF_TOKEN", "GITHUB_TOKEN", "VAST_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                          "CLAUDE_CODE_ENTRYPOINT", "DISPLAY"):
                    self.assertNotIn(k, spec["env"])
                # Confirm empty cwd & isolated home on disk have ZERO contaminated session artifacts
                self.assertEqual(os.listdir(spec["cwd"]), [])
                self.assertNotEqual(spec["env"]["HOME"], os.path.expanduser("~"))
                for bad in ("GEMINI.md", "AGENTS.md", "brain", "sessions", "history.jsonl", "skills", "memories"):
                    self.assertFalse(os.path.exists(os.path.join(spec["env"]["HOME"], bad)))
                    self.assertFalse(os.path.exists(os.path.join(spec["env"]["HOME"], ".gemini", bad)))
                # Confirm argv has NO dangerously/bypass flags
                for arg in spec["argv"]:
                    self.assertNotIn("dangerously", str(arg).lower())
                    self.assertNotIn("bypass", str(arg).lower())
                root_dir = spec["root_dir"]
            finally:
                blind_review.cleanup_sealed_exec_spec(spec)
            self.assertFalse(os.path.exists(root_dir))

        # Categorical provider ban still blocks claude!
        with self.assertRaises(PermissionError):
            blind_review.build_sealed_exec_spec("claude", prepare_dirs=False, hub=self.hub)

    def test_barrier_routes_and_league_tick_hook(self):
        from switchboard import barrier
        for method, path in (
            ("GET", "/api/projects/proj-alpha/blind-review"),
            ("GET", "/api/projects/proj-alpha/blind-review/br-123456"),
            ("POST", "/api/projects/proj-alpha/blind-review/dry-run"),
            ("POST", "/api/projects/proj-alpha/blind-review/config"),
            ("POST", "/api/projects/proj-alpha/blind-review/br-123456/cancel"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"route blocked: {method} {path}")

        _seed_division(self.store, project="proj-alpha", division="div-hook", entries=[
            {"name": "h1", "state": "T", "value": 10.0, "champion": True, "immediate": True, "receipt_sha256": "a" * 64},
            {"name": "h2", "state": "T", "value": 20.0, "immediate": True, "receipt_sha256": "b" * 64},
        ])
        out = league.tick(self.hub, project="proj-alpha", dry_run=True)
        self.assertIn("blind_review", out)
        br = out["blind_review"]
        self.assertEqual(br["schema"], "sb_blind_review_v1")
        self.assertTrue(br["dry_run"])
        self.assertFalse(br["results"][0]["enabled"])
        self.assertEqual(len(br["results"][0]["previews"]), 1)
        self.assertFalse(br["results"][0]["previews"][0]["would_spawn"])


if __name__ == "__main__":
    unittest.main()
