"""Anti-dual-amnesia orphan check & --review-after review clock tests (zero LLM tokens, deterministic)."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SB_STATE"] = tempfile.mkdtemp(prefix="sborph-")

from switchboard import barrier, fleet, orphans, queues  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, iso_from_epoch  # noqa: E402


class OrphansTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sborph-case-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        self.hub = Hub(self.store)
        self.store.upsert_project({"id": "chem", "name": "Chemistry"})
        self.store.upsert_project({"id": "switchboard", "name": "Switchboard"})

    def test_parse_review_after_formats_and_errors(self):
        base = 1_700_000_000.0
        self.assertEqual(orphans.parse_review_after("7d", now_s=base), iso_from_epoch(base + 7 * 86400))
        self.assertEqual(orphans.parse_review_after("2w", now_s=base), iso_from_epoch(base + 14 * 86400))
        self.assertEqual(orphans.parse_review_after("48h", now_s=base), iso_from_epoch(base + 48 * 3600))
        self.assertEqual(orphans.parse_review_after("2026-12-18", now_s=base), "2026-12-18T00:00:00Z")
        self.assertIsNone(orphans.parse_review_after("clear", now_s=base))
        self.assertIsNone(orphans.parse_review_after("", now_s=base))
        for bad in ("0d", "tomorrow", "2026-13-40", "99999d"):
            with self.assertRaises(ValueError):
                orphans.parse_review_after(bad, now_s=base)

    def test_scan_buckets_and_future_review_clock_suppression(self):
        now_s = time.time()
        # 1. Expired review-after on work item
        w_exp = fleet.work_add(self.hub, {"title": "Parked work expired", "project": "chem", "priority": 3,
                                          "review_after": iso_from_epoch(now_s - 3600)})
        # 2. Future review-after on old work item -> MUST NOT show as stale even though updated 20d ago!
        w_fut = fleet.work_add(self.hub, {"title": "Parked work future", "project": "chem", "priority": 3,
                                          "review_after": iso_from_epoch(now_s + 10 * 86400)})
        self.store.x("UPDATE work SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 20 * 86400), w_fut["id"]))
        # 3. Stale undated work item (>14d) — classic dual-amnesia near-miss (#1175 pattern)
        w_stale = fleet.work_add(self.hub, {"title": "Forgotten P3 todo", "project": "chem", "priority": 3})
        self.store.x("UPDATE work SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 18 * 86400), w_stale["id"]))
        # 4. Paused queue item untouched >7d without review_after
        q_paused = queues.enqueue(self.store, "chem", {"title": "Paused eval", "pool": "v100", "paused": True})
        self.store.x("UPDATE project_queue SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 9 * 86400), q_paused["id"]))
        # 5. Paused queue item with expired review_after
        q_exp = queues.enqueue(self.store, "chem", {"title": "Paused with expired clock", "pool": "v100", "paused": True,
                                                    "review_after": iso_from_epoch(now_s - 600)})
        # 6. Paused queue item with future review_after -> suppressed even if old
        q_fut = queues.enqueue(self.store, "chem", {"title": "Paused future clock", "pool": "v100", "paused": True,
                                                    "review_after": iso_from_epoch(now_s + 5 * 86400)})
        self.store.x("UPDATE project_queue SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 12 * 86400), q_fut["id"]))

        res = orphans.scan(self.hub, now_s=now_s)
        self.assertEqual(res["counts"]["total"], 4)
        self.assertEqual(res["counts"]["expired_review"], 2)
        self.assertEqual(res["counts"]["stale_paused_queue"], 1)
        self.assertEqual(res["counts"]["stale_work"], 1)
        got = {(it["source"], it["id"], it["bucket"]) for it in res["items"]}
        self.assertEqual(got, {
            ("work", w_exp["id"], "expired_review"),
            ("queue", q_exp["id"], "expired_review"),
            ("queue", q_paused["id"], "stale_paused_queue"),
            ("work", w_stale["id"], "stale_work"),
        })
        # Clearing review_after on done / resume
        w_done = fleet.work_update(self.hub, w_exp["id"], {"status": "done"})
        self.assertIsNone(w_done["review_after"])
        q_resumed = queues.transition(self.store, "chem", q_exp["id"], "resume")
        self.assertIsNone(q_resumed["review_after"])

    def test_one_shot_prompt_cooldown_and_1click_actions(self):
        now_s = time.time()
        w1 = fleet.work_add(self.hub, {"title": "Stale work A", "project": "chem", "priority": 3})
        self.store.x("UPDATE work SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 20 * 86400), w1["id"]))
        q1 = queues.enqueue(self.store, "chem", {"title": "Paused queue A", "pool": "v100", "paused": True})
        self.store.x("UPDATE project_queue SET updated_at=? WHERE id=?", (iso_from_epoch(now_s - 10 * 86400), q1["id"]))

        # First tick fires exactly ONE batched ask-modal decision with A/B/C options
        p1 = orphans.prompt_if_due(self.hub, now_s=now_s)
        self.assertTrue(p1["prompted"])
        did = p1["decision_id"]
        dec = self.store.decision(did)
        self.assertEqual(dec["options"], orphans.ORPHAN_OPTIONS)
        self.assertTrue(dec["question"].startswith("[Orphan review]"))

        # Second tick while open does NOT duplicate
        p2 = orphans.prompt_if_due(self.hub, now_s=now_s + 60)
        self.assertFalse(p2["prompted"])
        self.assertEqual(p2["reason"], "already_open")

        # 1-click "Re-park +14d" sets review_after=+14d on both items -> scan is now empty!
        self.hub.answer(did, orphans.OPT_REPARK)
        self.assertEqual(orphans.scan(self.hub, now_s=now_s + 120)["counts"]["total"], 0)
        self.assertIsNotNone(fleet.work_item(self.hub, w1["id"])["review_after"])
        self.assertIsNotNone(queues.show(self.store, "chem", q1["id"])["review_after"])

        # Fast-forward 15 days -> items become due again -> prompt fires -> test "Resume due paused"
        later = now_s + 15 * 86400
        p3 = orphans.prompt_if_due(self.hub, now_s=later)
        self.assertTrue(p3["prompted"])
        self.hub.answer(p3["decision_id"], orphans.OPT_RESUME)
        self.assertEqual(queues.show(self.store, "chem", q1["id"])["state"], "queued")

        # Test "Close stale" on a fresh stale pair
        w2 = fleet.work_add(self.hub, {"title": "Stale work B", "project": "chem", "priority": 3})
        self.store.x("UPDATE work SET updated_at=? WHERE id=?", (iso_from_epoch(later - 20 * 86400), w2["id"]))
        q2 = queues.enqueue(self.store, "chem", {"title": "Paused queue B", "pool": "v100", "paused": True})
        self.store.x("UPDATE project_queue SET updated_at=? WHERE id=?", (iso_from_epoch(later - 10 * 86400), q2["id"]))
        p4 = orphans.prompt_if_due(self.hub, now_s=later + 2 * 86400)
        self.assertTrue(p4["prompted"])
        self.hub.answer(p4["decision_id"], orphans.OPT_CLOSE)
        self.assertEqual(fleet.work_item(self.hub, w2["id"])["status"], "dropped")
        self.assertEqual(queues.show(self.store, "chem", q2["id"])["state"], "cancelled")

    def test_barrier_allows_read_only_orphans_and_protects_prompt_post(self):
        self.assertTrue(barrier.agent_may("GET", "/api/orphans"))
        self.assertFalse(barrier.agent_may("POST", "/api/orphans/prompt"))


if __name__ == "__main__":
    unittest.main()
