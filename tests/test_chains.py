"""Native Switchboard job chaining, standing soak backfill, and fleet pool keeper tests.
Run: python3 -m unittest tests.test_chains
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbchain-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_WORKSPACE"] = os.path.join(TMP, "ws")
os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)

from switchboard import barrier, chains, hosts, jobs  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, now  # noqa: E402


def _seed_gpu_node(hub, free_count=2, busy_count=1):
    """Put a fake GPU node host doc with free_count clean idle V100s and busy_count busy V100s into hub.s."""
    gpus = []
    cards = []
    for i in range(free_count + busy_count):
        uuid = f"GPU-11111111-0000-0000-0000-00000000000{i}"
        busy = i >= free_count
        gpus.append({
            "uuid": uuid, "name": "Tesla V100-SXM2-32GB", "vram_total_mib": 32768,
            "vram_used_mib": 18000 if busy else 300, "procs": [{"pid": 999, "vram_mib": 17700}] if busy else [],
        })
        cards.append({
            "uuid": uuid, "label": f"v100-{i}", "host": "compute-host-1", "fresh": True,
            "total_mib": 32768, "used_mib": 18000 if busy else 300,
            "held_mib": 18000 if busy else 0, "free_mib": 14768 if busy else 32468,
        })
    hub.s.x("INSERT OR REPLACE INTO hosts(name,cfg,doc,probed_at,ok) VALUES('gpu-node','{}',?,?,1)",
            (json.dumps({"gpus": gpus}), now()))
    return {"workboard": {"cards": cards}}


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.hosts_cfg = {
            "hosts": [
                {"name": "gpu-node", "ssh": "compute-host-1", "desktop": False, "order": 1, "reserve": {"cores": 1, "ram_gib": 16}, "labels": []},
                {"name": "local-box", "ssh": None, "desktop": True, "order": 2, "reserve": {"cores": 1, "ram_gib": 8}, "labels": []},
                {"name": "win-node", "ssh": "win-node-wsl", "desktop": False, "order": 3, "reserve": {"cores": 1, "ram_gib": 16}, "labels": []},
            ],
            "jobs": {"display_gpu": "avoid"},
            "budgets": {},
        }
        self.hub = Hub(Store(os.path.join(self.dir, "hub.db")))
        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg):
            chains.upsert_pool(self.hub, "gpu_v100", {
                "host": "gpu-node", "gpu_required": 1, "min_queue": 3, "alert_cooldown_s": 900,
                "notify_agents": ["worker-1", "fleet-mgr", "lead-1"],
            })
        self.hub.s.upsert_project({"id": "chemistry", "name": "Chemistry"})
        for aid in ("worker-1", "fleet-mgr", "lead-1"):
            self.hub.s.add_agent({"id": aid, "project": "chemistry", "title": aid, "provider": "antigravity",
                                  "account": "antigravity", "mode": "terminal", "session_id": None,
                                  "cwd": self.dir, "state": "idle"})
        self.submitted = []

        def fake_submit(hub, b):
            jid = f"job-test-{len(self.submitted) + 1:03d}"
            self.submitted.append((jid, dict(b)))
            hub.s.x(
                "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
                "hours,state,lane,created_at,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running',?,?,?)",
                (jid, b["name"], b["project"], b["agent"], b["host"], f"sb-job-{jid}.service", b["cwd"],
                 json.dumps(b["argv"]), b["threads"], b["mem_mib"], b["gpu_mib"], b["gpu_uuid"], b["hours"],
                 b["lane"], now(), now()),
            )
            return jobs.view(hub.s.one("SELECT * FROM jobs WHERE id=?", (jid,)))

        self.fake_submit = fake_submit

    def test_dependency_chain_runs_step2_only_after_step1_finishes(self):
        wb = _seed_gpu_node(self.hub, free_count=2, busy_count=0)
        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(jobs, "placers_view", return_value=wb), \
                mock.patch.object(jobs, "submit", side_effect=self.fake_submit):
            t1 = chains.add(self.hub, {"pool": "gpu_v100", "name": "step1", "project": "chemistry",
                                       "agent": "worker-1", "cwd": self.dir, "argv": ["python3", "s1.py"]})
            t2 = chains.add(self.hub, {"pool": "gpu_v100", "name": "step2", "project": "chemistry",
                                       "agent": "worker-1", "cwd": self.dir, "argv": ["python3", "s2.py"],
                                       "after_id": t1["id"]})
            self.assertEqual(t1["state"], "running")
            self.assertEqual(t2["state"], "queued")
            self.assertEqual(len(self.submitted), 1)

            # Finish step1 -> tick chains step2 immediately and sends Switchboard notification
            self.hub.s.x("UPDATE jobs SET state='finished', exit_code=0, finished_at=? WHERE id=?", (now(), t1["job_id"]))
            res = chains.tick(self.hub)
            self.assertEqual(res["reconciled"], [("done", t1["id"], t1["job_id"])])
            self.assertEqual(len(res["launched"]), 1)
            self.assertEqual(chains.show(self.hub, t1["id"])["state"], "done")
            self.assertEqual(chains.show(self.hub, t2["id"])["state"], "running")
            msgs = [r["body"] for r in self.hub.s.q("SELECT body FROM messages WHERE to_agent='worker-1'")]
            self.assertTrue(any("[CHAIN DONE]" in m and "step1" in m for m in msgs), msgs)
            self.assertTrue(any("[CHAIN RUNNING TASK]" in m and "step2" in m for m in msgs), msgs)

    def test_soak_auto_requeues_on_finish_and_preemption_without_burning_attempts(self):
        wb = _seed_gpu_node(self.hub, free_count=1, busy_count=0)
        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(jobs, "placers_view", return_value=wb), \
                mock.patch.object(jobs, "submit", side_effect=self.fake_submit):
            soak = chains.add(self.hub, {"pool": "gpu_v100", "name": "soak-v100", "project": "chemistry",
                                         "agent": "lead-1", "cwd": self.dir, "argv": ["python3", "soak.py"],
                                         "soak": True, "max_runs": 2})
            self.assertEqual(soak["state"], "running")
            self.assertEqual(soak["priority"], chains.SOAK_PRIORITY)

            # Simulate gpu-workboard preemption -> must auto-requeue & relaunch without burning attempts
            j1 = soak["job_id"]
            self.hub.s.x("UPDATE jobs SET state='preempted', reason='higher priority', finished_at=? WHERE id=?",
                         (now(), j1))
            chains.tick(self.hub)
            s_after_preempt = chains.show(self.hub, soak["id"])
            self.assertEqual(s_after_preempt["state"], "running")
            self.assertEqual(s_after_preempt["attempts"], 0)
            self.assertEqual(s_after_preempt["runs_done"], 0)
            self.assertNotEqual(s_after_preempt["job_id"], j1)

            # Finish run 1 -> auto-chains into run 2
            j2 = s_after_preempt["job_id"]
            self.hub.s.x("UPDATE jobs SET state='finished', exit_code=0, finished_at=? WHERE id=?", (now(), j2))
            chains.tick(self.hub)
            s_run2 = chains.show(self.hub, soak["id"])
            self.assertEqual(s_run2["state"], "running")
            self.assertEqual(s_run2["runs_done"], 1)

            # Finish run 2 (reaches max_runs=2) -> done
            self.hub.s.x("UPDATE jobs SET state='finished', exit_code=0, finished_at=? WHERE id=?",
                         (now(), s_run2["job_id"]))
            chains.tick(self.hub)
            self.assertEqual(chains.show(self.hub, soak["id"])["state"], "done")
            self.assertEqual(chains.show(self.hub, soak["id"])["runs_done"], 2)

    def test_idle_pool_alert_and_halt_guard(self):
        wb = _seed_gpu_node(self.hub, free_count=3, busy_count=0)
        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(jobs, "placers_view", return_value=wb), \
                mock.patch.object(jobs, "submit", side_effect=self.fake_submit):
            alerts = chains.check_alerts(self.hub)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["pool"], "gpu_v100")
            self.assertEqual(alerts[0]["kind"], "IDLE_POOL_ALERT")
            self.assertIn("worker-1", alerts[0]["sent"])
            # Debounced immediately on next tick
            self.assertEqual(chains.check_alerts(self.hub), [])

            # Raise HALT on gpu-node -> nothing dispatches
            self.hub.s.set_setting("halt", {"active": True, "by": "owner", "at": now(), "reason": "test", "hosts": ["gpu-node"]})
            t = chains.add(self.hub, {"pool": "gpu_v100", "name": "blocked-by-halt", "project": "chemistry",
                                      "agent": "worker-1", "cwd": self.dir, "argv": ["true"]})
            self.assertEqual(t["state"], "queued")
            self.assertEqual(len(self.submitted), 0)

    def test_barrier_allows_agent_chain_routes(self):
        for method, path in (("GET", "/api/chains"), ("GET", "/api/chains/12"),
                             ("POST", "/api/chains"), ("POST", "/api/chains/12/pause"),
                             ("POST", "/api/chains/12/resume"), ("POST", "/api/chains/12/cancel"),
                             ("POST", "/api/chains/12/retry"), ("POST", "/api/chains/pools/gpu_v100")):
            self.assertTrue(barrier.agent_may(method, path), f"{method} {path}")


if __name__ == "__main__":
    unittest.main()
