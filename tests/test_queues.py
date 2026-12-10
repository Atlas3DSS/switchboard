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
        }, actor="bench-worker")
        self.assertFalse(a["deduped"])
        # Re-enqueueing the same active key returns existing item without duplicating
        a_dup = queues.enqueue(self.store, "chemistry", {
            "title": "low prio eval retry", "pool": "colab_g4", "priority": 60, "key": "eval-1",
        }, actor="bench-worker")
        self.assertTrue(a_dup["deduped"])
        self.assertEqual(a_dup["id"], a["id"])

        b = queues.enqueue(self.store, "chemistry", {
            "title": "urgent p10 benchmark", "pool": "colab_g4", "priority": 10, "key": "bench-urgent",
            "resources": {"gpu_gib": 32, "threads": 6}, "payload": {"slot_affinity": "G4-2"},
        }, actor="lead-1")
        self.assertFalse(b["deduped"])

        # Isolated to chemistry: demo-app queue stays empty
        self.assertEqual(queues.list_queue(self.store, "demo-app")["items"], [])

        # Atomic claim picks highest priority (lowest number) first
        c1 = queues.claim(self.store, "chemistry", actor="fleet-mgr-2", pool="colab_g4")
        self.assertEqual(c1["id"], b["id"])
        self.assertEqual(c1["state"], "claimed")
        self.assertEqual(c1["claimed_by"], "fleet-mgr-2")
        self.assertEqual(c1["attempts"], 1)

        # Second claim gets the remaining item; third returns None
        c2 = queues.claim(self.store, "chemistry", actor="fleet-mgr-2", pool="colab_g4")
        self.assertEqual(c2["id"], a["id"])
        self.assertIsNone(queues.claim(self.store, "chemistry", actor="fleet-mgr-2", pool="colab_g4"))

        # Snapshot file is written atomically under $STATE/queues/chemistry.json
        snap = queues.snapshot_path("chemistry")
        self.assertTrue(os.path.isfile(snap))
        with open(snap) as f:
            doc = json.load(f)
        self.assertEqual(doc["counts"]["claimed"], 2)
        self.assertEqual(len(doc["items"]), 2)

    def test_dependency_blocks_until_done(self):
        first = queues.enqueue(self.store, "chemistry", {"title": "stage 1", "pool": "gpu_v100", "priority": 20}, actor="a")
        second = queues.enqueue(self.store, "chemistry", {
            "title": "stage 2", "pool": "gpu_v100", "priority": 10, "depends_on": first["id"],
        }, actor="a")
        view = queues.list_queue(self.store, "chemistry")
        by_id = {x["id"]: x for x in view["items"]}
        self.assertEqual(by_id[second["id"]]["effective_state"], "blocked")
        self.assertEqual(view["counts"]["blocked"], 1)

        # Claim skips higher-priority blocked item and picks stage 1
        c1 = queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100")
        self.assertEqual(c1["id"], first["id"])
        self.assertIsNone(queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100"))

        # Once stage 1 finishes, stage 2 becomes claimable
        queues.transition(self.store, "chemistry", first["id"], "done", {"summary": "ok"}, actor="mgr")
        c2 = queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100")
        self.assertEqual(c2["id"], second["id"])

    def test_tick_syncs_linked_job_and_releases_expired_lease(self):
        # 1. Linked sb job finishes (jobs.FINAL uses "finished") -> tick marks queue item done
        it = queues.enqueue(self.store, "chemistry", {"title": "linked run", "pool": "gpu_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100")
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-test-1", "linked-run", "chemistry", "mgr", "finished", 0, now(), now()),
        )
        queues.transition(self.store, "chemistry", it["id"], "start", {"job_id": "job-test-1"}, actor="mgr")

        # 2. Linked sb job preempted -> manual queue item (attempts < max_attempts) requeues
        pre = queues.enqueue(self.store, "chemistry", {"title": "preemptable run", "pool": "gpu_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100")
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,reason,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-test-pre", "pre-run", "chemistry", "mgr", "preempted", "interactive turn", now(), now()),
        )
        queues.transition(self.store, "chemistry", pre["id"], "start", {"job_id": "job-test-pre"}, actor="mgr")

        # 3. Linked sb job lost -> marks failed
        lost = queues.enqueue(self.store, "chemistry", {"title": "lost run", "pool": "gpu_v100"}, actor="a")
        queues.claim(self.store, "chemistry", actor="mgr", pool="gpu_v100")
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
            ("GET", "/api/queue/lull"),
            ("POST", "/api/queue/lull"),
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
            ("job-sync-1", "v100-bench", "chemistry", "bench-worker", "gpu-node", 8, 24576, 30720, "running", now(), now()),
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
        self.assertEqual(keys["sbjob:job-sync-1"]["pool"], "gpu-node_gpu")
        self.assertEqual(keys["sbjob:job-sync-1"]["state"], "running")
        self.assertIn("g4:g4-bench-1", keys)
        self.assertEqual(keys["g4:g4-bench-1"]["pool"], "colab_g4")
        self.assertEqual(keys["g4:g4-bench-1"]["claimed_by"], "G4-2")


class LullKeeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        self.old_g4 = queues.G4_QUEUE_DB
        os.environ["SB_STATE"] = self.tmp.name
        queues.G4_QUEUE_DB = None
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        queues.init(self.store)
        self.notifies = []
        self.hub = SimpleNamespace(
            s=self.store,
            _host_pressure={},
            lead_of=lambda pid: (self.store.project(pid) or {}).get("lead"),
            agent_exhausted=lambda ag: None,
            notify=lambda *a, **kw: self.notifies.append((a, kw)),
        )
        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,lead,updated_at) VALUES(?,?,0,0,?,?)",
            ("alpha", "Alpha", "alpha-lead", now()),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,mode,paused,gone,state,role,created_at) VALUES(?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-lead", "alpha", "Alpha Lead", "antigravity", "terminal", "lead", now()),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,mode,paused,gone,state,role,created_at) VALUES(?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-fleet-mgr", "alpha", "Fleet Manager", "antigravity", "terminal", "worker", now()),
        )

    def tearDown(self):
        self.store.db.close()
        queues.G4_QUEUE_DB = self.old_g4
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def _fleet(self, *, rig_util=0, rig_used_mib=100, rig_total_mib=32768, extra_host=False):
        hosts_list = [{"name": "rig", "reserve": {"cores": 2, "ram_gib": 4}}]
        rows = {
            "rig": {
                "ok": 1,
                "doc": {
                    "cpu": {"cores": 16, "threads": 32, "load": [0.5]},
                    "memory": {"total_mib": 65536, "available_mib": 49152},
                    "gpus": [
                        {"uuid": "GPU-RIG-0", "name": "NVIDIA Tesla V100-SXM2-32GB", "index": 0,
                         "util": rig_util, "vram_total_mib": rig_total_mib, "vram_used_mib": rig_used_mib},
                    ],
                },
            }
        }
        if extra_host:
            hosts_list.append({"name": "box", "reserve": {"cores": 2, "ram_gib": 4}})
            rows["box"] = {
                "ok": 1,
                "doc": {
                    "cpu": {"cores": 16, "threads": 32, "load": [0.2]},
                    "memory": {"total_mib": 65536, "available_mib": 40960},
                    "gpus": [
                        {"uuid": "GPU-BOX-0", "name": "NVIDIA GeForce RTX 4090", "index": 0,
                         "util": 0, "vram_total_mib": 24576, "vram_used_mib": 200},
                    ],
                },
            }
        return {"hosts": hosts_list, "jobs": {}}, rows

    def test_lull_threshold_cooldown_and_quiet_targeting(self):
        cfg, rows = self._fleet()
        # Add 4 runnable items + 1 paused + 1 blocked + 1 non-GPU 'any' doc item
        p_dep = queues.enqueue(self.store, "alpha", {"title": "p20 first", "pool": "rig_v100", "priority": 20}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p10 blocked", "pool": "rig_v100", "priority": 10, "depends_on": p_dep["id"]}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p05 paused", "pool": "rig_v100", "priority": 5, "paused": True}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p30 second", "pool": "rig_v100", "priority": 30}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p40 any gpu", "pool": "any", "priority": 40, "kind": "eval"}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p01 any doc", "pool": "any", "priority": 1, "kind": "doc"}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "p50 fourth", "pool": "rig_v100", "priority": 50}, actor="u")

        t0 = 1_700_000_000.0
        # First observation starts idle clock -> no nudge yet
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0), [])
        # Still under default 10 min threshold (9m59s)
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0 + 599), [])

        # At 10m01s -> ONE nudge to fleet manager with top 3 runnable items, 0 owner notifications
        nudges = queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0 + 601)
        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["target"], "alpha-fleet-mgr")
        self.assertEqual(nudges[0]["pool"], "rig_v100")
        self.assertEqual(len(nudges[0]["items"]), 3)
        self.assertEqual(self.notifies, [])

        msgs = self.store.q("SELECT * FROM messages WHERE to_agent='alpha-fleet-mgr'")
        self.assertEqual(len(msgs), 1)
        body = msgs[0]["body"]
        self.assertIn("[LULL KEEPER]", body)
        self.assertIn("p20 first", body)
        self.assertIn("p30 second", body)
        self.assertIn("p50 fourth", body)  # exact pool ranks ahead of 'any'
        self.assertNotIn("p10 blocked", body)
        self.assertNotIn("p05 paused", body)
        self.assertNotIn("p01 any doc", body)

        # Within 30m cooldown -> no second nudge even after first message is delivered/finished
        self.store.x("UPDATE messages SET state='done' WHERE id=?", (msgs[0]["id"],))
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0 + 601 + 1700), [])

        # Cooldown survives fresh hub restart (persisted lull_keeper_last)
        fresh_hub = SimpleNamespace(
            s=self.store, _host_pressure={},
            lead_of=self.hub.lead_of, agent_exhausted=self.hub.agent_exhausted,
        )
        fresh_hub._lull_idle_since = {"rig_v100": t0}
        self.assertEqual(queues.lull_tick(fresh_hub, cfg=cfg, rows=rows, now_s=t0 + 601 + 1750), [])

        # After 30m cooldown elapses -> nudges again; falls back to lead if fleet manager paused
        self.store.x("UPDATE agents SET paused=1 WHERE id='alpha-fleet-mgr'")
        n2 = queues.lull_tick(fresh_hub, cfg=cfg, rows=rows, now_s=t0 + 601 + 1805)
        self.assertEqual(len(n2), 1)
        self.assertEqual(n2[0]["target"], "alpha-lead")

        # While a [LULL KEEPER] message is still queued on target, do not stack another even past cooldown
        n3 = queues.lull_tick(fresh_hub, cfg=cfg, rows=rows, now_s=t0 + 601 + 4000)
        self.assertEqual(n3, [])

    def test_lull_respects_halt_pressure_pause_opt_out_and_pool_matching(self):
        cfg, rows = self._fleet(extra_host=True)
        queues.enqueue(self.store, "alpha", {"title": "rig job", "pool": "rig_v100", "priority": 20}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "box job", "pool": "box_4090", "priority": 20}, actor="u")
        queues.enqueue(self.store, "alpha", {"title": "remote colab", "pool": "colab_g4", "priority": 10}, actor="u")
        t0 = 1_700_010_000.0

        # 1. Global HALT blocks all pools
        self.store.set_setting("halt", {"scope": "all", "reason": "test"})
        self.assertEqual(queues.idle_gpu_pools(self.hub, cfg=cfg, rows=rows), {})
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0), [])

        # 2. Host-scoped HALT on 'rig' allows 'box'
        self.store.set_setting("halt", {"scope": ["rig"], "hosts": ["rig"], "reason": "rig maint"})
        pools = queues.idle_gpu_pools(self.hub, cfg=cfg, rows=rows)
        self.assertNotIn("rig_v100", pools)
        self.assertIn("box_4090", pools)
        self.store.set_setting("halt", None)

        # 3. Host pressure on 'box' skips 'box'
        self.hub._host_pressure = {"box": {"tripped": True}}
        pools = queues.idle_gpu_pools(self.hub, cfg=cfg, rows=rows)
        self.assertIn("rig_v100", pools)
        self.assertNotIn("box_4090", pools)
        self.hub._host_pressure = {}

        # 4. Per-project opt-out suppresses nudge; opt-in re-enables
        queues.set_lull_config(self.store, {"opt_out_project": "alpha"}, project_scope="alpha")
        self.hub._lull_idle_since = {"rig_v100": t0 - 900, "box_4090": t0 - 900}
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0), [])
        queues.set_lull_config(self.store, {"opt_in_project": "alpha"}, project_scope="alpha")

        # 5. Paused project suppresses nudge
        self.store.x("UPDATE projects SET paused=1 WHERE id='alpha'")
        self.assertEqual(queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0), [])
        self.store.x("UPDATE projects SET paused=0 WHERE id='alpha'")

        # 6. Running GPU job on rig_v100 removes rig_v100 from idle pools and resets its idle timer
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,host,gpu_uuid,gpu_mib,state,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("job-rig-busy", "busy", "alpha", "alpha-fleet-mgr", "rig", "GPU-RIG-0", 16384, "running", now()),
        )
        pools = queues.idle_gpu_pools(self.hub, cfg=cfg, rows=rows)
        self.assertNotIn("rig_v100", pools)
        self.assertIn("box_4090", pools)

        # 7. Running lull_tick now only nudges for box_4090 and clears rig_v100 idle clock
        nudges = queues.lull_tick(self.hub, cfg=cfg, rows=rows, now_s=t0)
        self.assertEqual([n["pool"] for n in nudges], ["box_4090"])
        self.assertNotIn("rig_v100", self.hub._lull_idle_since)

    def test_lull_config_scoping_and_validation(self):
        # Non-maintainer project agent can opt out/in and set target for own project only
        c = queues.set_lull_config(self.store, {"opt_out_project": "alpha", "target_project": "alpha", "target_agent": "alpha-lead"}, project_scope="alpha")
        self.assertIn("alpha", c["opt_out"])
        self.assertEqual(c["targets"]["alpha"], "alpha-lead")
        with self.assertRaises(PermissionError):
            queues.set_lull_config(self.store, {"opt_out_project": "beta"}, project_scope="alpha")
        with self.assertRaises(PermissionError):
            queues.set_lull_config(self.store, {"enabled": False}, project_scope="alpha")
        with self.assertRaises(PermissionError):
            queues.set_lull_config(self.store, {"lull_minutes": 15}, project_scope="alpha")
        # Owner / maintainer can update global knobs and clear target
        c2 = queues.set_lull_config(self.store, {"lull_minutes": 12, "cooldown_minutes": 45, "target_project": "alpha", "target_agent": "auto"})
        self.assertEqual(c2["lull_minutes"], 12.0)
        self.assertEqual(c2["cooldown_minutes"], 45.0)
        self.assertNotIn("alpha", c2["targets"])
        with self.assertRaises(ValueError):
            queues.set_lull_config(self.store, {"lull_minutes": 0})


if __name__ == "__main__":
    unittest.main()
