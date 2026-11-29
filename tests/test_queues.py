"""Unit tests for switchboard/queues.py (canonical per-project work/compute queue)."""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from switchboard import barrier, queues, shared
from switchboard.store import Store, iso_from_epoch, now


class QueuesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        self.old_g4 = queues.G4_QUEUE_DB
        os.environ["SB_STATE"] = self.tmp.name
        queues.G4_QUEUE_DB = None
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        queues.init(self.store)
        self.hub = SimpleNamespace(s=self.store)

    def tearDown(self):
        self.store.db.close()
        queues.G4_QUEUE_DB = self.old_g4
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def test_enqueue_dedupe_and_priority_claim(self):
        a = queues.enqueue(self.store, "chemistry", {
            "title": "low prio eval", "pool": "colab_g4", "priority": 60, "key": "eval-1",
            "command": "python run.py --eval 1", "work_item": "#981",
        }, actor="bechmarkian")
        self.assertFalse(a["deduped"])
        # Re-enqueueing the same active key returns existing item without duplicating
        a_dup = queues.enqueue(self.store, "chemistry", {
            "title": "low prio eval retry", "pool": "colab_g4", "priority": 60, "key": "eval-1",
        }, actor="bechmarkian")
        self.assertTrue(a_dup["deduped"])
        self.assertEqual(a_dup["id"], a["id"])

        b = queues.enqueue(self.store, "chemistry", {
            "title": "urgent p10 benchmark", "pool": "colab_g4", "priority": 10, "key": "bench-urgent",
            "resources": {"gpu_gib": 32, "threads": 6}, "payload": {"slot_affinity": "G4-2"},
        }, actor="inkling-agent")
        self.assertFalse(b["deduped"])

        # Isolated to chemistry: neuropedia queue stays empty
        self.assertEqual(queues.list_queue(self.store, "neuropedia")["items"], [])

        # Atomic claim picks highest priority (lowest number) first
        c1 = queues.claim(self.store, "chemistry", actor="fleet-managr-2", pool="colab_g4")
        self.assertEqual(c1["id"], b["id"])
        self.assertEqual(c1["state"], "claimed")
        self.assertEqual(c1["claimed_by"], "fleet-managr-2")
        self.assertEqual(c1["attempts"], 1)

        # Second claim gets the remaining item; third returns None
        c2 = queues.claim(self.store, "chemistry", actor="fleet-managr-2", pool="colab_g4")
        self.assertEqual(c2["id"], a["id"])
        self.assertIsNone(queues.claim(self.store, "chemistry", actor="fleet-managr-2", pool="colab_g4"))

        # Snapshot file is written atomically under $STATE/queues/chemistry.json
        snap = queues.snapshot_path("chemistry")
        self.assertTrue(os.path.isfile(snap))
        with open(snap) as f:
            doc = json.load(f)
        self.assertEqual(doc["counts"]["claimed"], 2)
        self.assertEqual(len(doc["items"]), 2)

    def test_dependency_blocks_until_done(self):
        first = queues.enqueue(self.store, "chemistry", {"title": "stage 1", "pool": "quincy_v100", "priority": 20}, actor="a")
        second = queues.enqueue(self.store, "chemistry", {
            "title": "stage 2", "pool": "quincy_v100", "priority": 10, "depends_on": first["id"],
        }, actor="a")
        view = queues.list_queue(self.store, "chemistry")
        by_id = {x["id"]: x for x in view["items"]}
        self.assertEqual(by_id[second["id"]]["effective_state"], "blocked")
        self.assertEqual(view["counts"]["blocked"], 1)

        # Claim skips higher-priority blocked item and picks stage 1
        c1 = queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100")
        self.assertEqual(c1["id"], first["id"])
        self.assertIsNone(queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100"))

        # Once stage 1 finishes, stage 2 becomes claimable
        queues.transition(self.store, "chemistry", first["id"], "done", {"summary": "ok"}, actor="mgr")
        c2 = queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100")
        self.assertEqual(c2["id"], second["id"])

    def test_tick_syncs_linked_job_and_releases_expired_lease(self):
        # 1. Linked sb job finishes (jobs.FINAL uses "finished") -> tick marks queue item done
        it = queues.enqueue(self.store, "chemistry", {"title": "linked run", "pool": "quincy_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100")
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-test-1", "linked-run", "chemistry", "mgr", "finished", 0, now(), now()),
        )
        queues.transition(self.store, "chemistry", it["id"], "start", {"job_id": "job-test-1"}, actor="mgr")

        # 2. Linked sb job preempted -> manual queue item (attempts < max_attempts) requeues
        pre = queues.enqueue(self.store, "chemistry", {"title": "preemptable run", "pool": "quincy_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100")
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,reason,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-test-pre", "pre-run", "chemistry", "mgr", "preempted", "interactive turn", now(), now()),
        )
        queues.transition(self.store, "chemistry", pre["id"], "start", {"job_id": "job-test-pre"}, actor="mgr")

        # 3. Linked sb job lost -> marks failed
        lost = queues.enqueue(self.store, "chemistry", {"title": "lost run", "pool": "quincy_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="quincy_v100")
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,reason,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-test-lost", "lost-run", "chemistry", "mgr", "lost", "host reboot", now(), now()),
        )
        queues.transition(self.store, "chemistry", lost["id"], "start", {"job_id": "job-test-lost"}, actor="mgr")

        # 4. Claimed item with expired lease and no job -> tick releases back to queued
        stale = queues.enqueue(self.store, "chemistry", {"title": "orphaned claim", "pool": "colab_g4"}, actor="a")
        queues.claim(self.store, "chemistry", actor="dead-mgr", pool="colab_g4")
        past = iso_from_epoch(time.time() - 60)
        self.store.x("UPDATE project_queue SET lease_until=? WHERE id=?", (past, stale["id"]))

        res = queues.tick(self.hub)
        self.assertIn("chemistry", res["reconciled_projects"])
        self.assertEqual(queues.show(self.store, "chemistry", it["id"])["state"], "done")
        self.assertEqual(queues.show(self.store, "chemistry", pre["id"])["state"], "queued")
        self.assertEqual(queues.show(self.store, "chemistry", lost["id"])["state"], "failed")
        s_after = queues.show(self.store, "chemistry", stale["id"])
        self.assertEqual(s_after["state"], "queued")
        self.assertIsNone(s_after["claimed_by"])

    def test_soak_requeues_until_max_runs(self):
        it = queues.enqueue(self.store, "chemistry", {
            "title": "blackwell soak", "pool": "colab_g4", "soak": True, "max_runs": 2,
        }, actor="mgr")
        self.assertEqual(it["priority"], 90)
        queues.claim(self.store, "chemistry", actor="mgr", pool="colab_g4")
        r1 = queues.transition(self.store, "chemistry", it["id"], "done", {"summary": "run 1 ok"}, actor="mgr")
        self.assertEqual(r1["state"], "queued")
        self.assertEqual(r1["runs_done"], 1)
        queues.claim(self.store, "chemistry", actor="mgr", pool="colab_g4")
        r2 = queues.transition(self.store, "chemistry", it["id"], "done", {"summary": "run 2 ok"}, actor="mgr")
        self.assertEqual(r2["state"], "done")
        self.assertEqual(r2["runs_done"], 2)

    def test_barrier_routes_and_launch_notes(self):
        for method, path in [
            ("GET", "/api/projects/chemistry/queue"),
            ("GET", "/api/projects/chemistry/queue/next"),
            ("GET", "/api/projects/chemistry/queue/42"),
            ("POST", "/api/projects/chemistry/queue"),
            ("POST", "/api/projects/chemistry/queue/claim"),
            ("POST", "/api/projects/chemistry/queue/42/start"),
            ("POST", "/api/projects/chemistry/queue/42/done"),
            ("PATCH", "/api/projects/chemistry/queue/42"),
        ]:
            self.assertTrue(any(rx.fullmatch(path) for rx in barrier.AGENT_ROUTES[method]), f"missing {method} {path}")
        # Hard delete stays owner/maintainer only
        self.assertFalse(any(rx.fullmatch("/api/projects/chemistry/queue/42") for rx in barrier.AGENT_ROUTES["DELETE"]))

        for prov in ("antigravity", "claude"):
            note = shared.launch_note({"id": "w1", "project": "chemistry", "provider": prov})
            self.assertIn("CANONICAL PROJECT QUEUE (`sb queue`)", note)
            self.assertIn("sb queue claim", note)

    def test_sync_sb_jobs_and_g4_queue(self):
        import sqlite3
        # 1. Active sb job with no manual queue entry gets mirrored cleanly
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,host,threads,mem_mib,gpu_mib,state,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("job-sync-1", "v100-bench", "chemistry", "bechmarkian", "quincy", 8, 24576, 30720, "running", now(), now()),
        )
        touched = queues._sync_sb_jobs(self.store)
        self.assertIn("chemistry", touched)
        # 2. External g4_continuous_queue SQLite mirrors into chemistry cleanly (read-only)
        g4_db = os.path.join(self.tmp.name, "g4.sqlite")
        c = sqlite3.connect(g4_db)
        c.execute(
            """CREATE TABLE tasks(id INTEGER PRIMARY KEY, task_key TEXT, target_pool TEXT, priority INTEGER,
               work_item TEXT, kind TEXT, slot_affinity TEXT, model_cache_key TEXT, payload_json TEXT,
               vram_gib INTEGER, ram_gib INTEGER, threads INTEGER, hours REAL, state TEXT,
               claimed_by_slot TEXT, attempts INTEGER, max_attempts INTEGER, result_path TEXT,
               created_utc TEXT, updated_utc TEXT, started_utc TEXT, completed_utc TEXT, last_error TEXT)"""
        )
        c.execute(
            "INSERT INTO tasks VALUES(1,'g4-bench-1','colab_g4',20,'#981','colab_command','any',NULL,'{\"cmd\":\"echo hi\"}',"
            "96,32,8,2.0,'running','G4-2',1,3,'','2026-11-28T10:00:00Z','2026-11-28T10:05:00Z','2026-11-28T10:01:00Z',NULL,'')"
        )
        c.commit()
        c.close()
        self.assertTrue(queues._sync_g4_queue(self.store, db_path=g4_db, project="chemistry"))
        q = queues.list_queue(self.store, "chemistry")
        keys = {x["key"]: x for x in q["items"]}
        self.assertIn("sbjob:job-sync-1", keys)
        self.assertEqual(keys["sbjob:job-sync-1"]["pool"], "quincy_gpu")
        self.assertEqual(keys["sbjob:job-sync-1"]["state"], "running")
        self.assertIn("g4:g4-bench-1", keys)
        self.assertEqual(keys["g4:g4-bench-1"]["pool"], "colab_g4")
        self.assertEqual(keys["g4:g4-bench-1"]["claimed_by"], "G4-2")


if __name__ == "__main__":
    unittest.main()
