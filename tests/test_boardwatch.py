"""The hub notices a host the GPU workboard has gone blind to, repairs its telemetry and pages the owner."""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="sbbw-")
os.environ["SB_STATE"] = TMP
sys.path.insert(0, ROOT)

from switchboard import boardwatch, placers  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store  # noqa: E402

CFG = {"hosts": [{"name": "node-a", "ssh": "node-a"}, {"name": "node-b", "ssh": None}]}
ROWS = {"node-a": {"ok": 1, "doc": {"gpus": [{"uuid": "U1"}, {"uuid": "U2"}]}},
        "node-b": {"ok": 1, "doc": {"gpus": [{"uuid": "U3"}]}}}


def board(fresh):
    return {"available": True, "cards": [{"uuid": "U1", "label": "gpu-0", "fresh": fresh},
                                         {"uuid": "U2", "label": "gpu-1", "fresh": fresh},
                                         {"uuid": "U3", "label": "node-b-3090", "fresh": True}]}


class BoardWatch(unittest.TestCase):
    def test_stale_host_is_repaired_then_paged_then_cleared(self):
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        ran = []

        def run(host, script, timeout=0):
            ran.append((host["name"], script))
            return 0, "timer=enabled/active publish=success\n", ""

        self.assertEqual(boardwatch.check(h, CFG, board(True), ROWS, now=1000, run=run), [])
        self.assertEqual(boardwatch.check(h, CFG, board(False), ROWS, now=1000, run=run), [("repair", "node-a")])
        self.assertIn("enable --now gpu-workboard-telemetry.timer", ran[0][1])
        self.assertEqual(boardwatch.check(h, CFG, board(False), ROWS, now=1030, run=run), [])  # no repair storm
        self.assertEqual(h.notifications()["need"], 0)
        did = boardwatch.check(h, CFG, board(False), ROWS, now=1000 + boardwatch.PAGE_S, run=run)
        self.assertEqual(did, [("repair", "node-a"), ("paged", "node-a")])
        boardwatch.check(h, CFG, board(False), ROWS, now=1000 + boardwatch.PAGE_S + 300, run=run)
        need = [n for n in h.notifications()["items"] if n["level"] == "need"]
        self.assertEqual(len(need), 1)  # paged once, not every tick
        self.assertIn("cannot see node-a: 2 card(s)", need[0]["text"])
        self.assertEqual(boardwatch.check(h, CFG, board(True), ROWS, now=2000, run=run), [("recovered", "node-a")])

    def test_no_verdict_without_the_board_or_the_host(self):
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        run = lambda *a, **k: self.fail("nothing to repair")  # noqa: E731
        self.assertEqual(boardwatch.check(h, CFG, {"available": True, "error": "x"}, ROWS, now=1, run=run), [])
        down = {**ROWS, "node-a": {"ok": 0, "doc": ROWS["node-a"]["doc"]}}
        self.assertEqual(boardwatch.check(h, CFG, board(False), down, now=1, run=run), [])

    def test_preempted_rows_are_history_not_open_leases(self):
        data = {"fleet": {"cards": []}, "jobs": [{"id": "a", "status": "running"}, {"id": "b", "status": "preempted"},
                                                 {"id": "c", "status": "queued"}, {"id": "d", "status": "released"}]}
        cfg = {"hosts": [{"name": "node-b", "ssh": None}]}
        old = placers._wb, placers.available
        placers._wb, placers.available = (lambda *a, **k: (0, data, "")), (lambda c: {"gpu_workboard": True, "cpu_run": False})
        try:
            wb = placers.wb_status(cfg)
        finally:
            placers._wb, placers.available = old
        self.assertEqual(([j["id"] for j in wb["jobs"]], [j["id"] for j in wb["preempted"]]), (["a", "c"], ["b"]))

    def test_deadlock_ready_watchdog_alerts_once_and_clears(self):
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        wb_ready = {
            "available": True,
            "cards": [{"uuid": "U3", "label": "node-b-3090", "fresh": True}],
            "jobs": [{"id": "gpu-dl-1", "label": "mazer-pair", "project": "music", "status": "queued",
                      "host": "host-b", "reason": "ready: backfill", "ready_since": 1000.0,
                      "acquire_attempt": None, "note": "private ram gate"}],
            "watchdog": {"deadlock_ready": [{"job_id": "gpu-dl-1", "project": "music", "label": "mazer-pair",
                                             "target_host": "host-b", "ready_seconds": 150.0,
                                             "decision_reason": "ready: backfill", "note": "private ram gate"}]},
        }
        did1 = boardwatch.check_ready_deadlocks(h, wb_ready, now=1150.0)
        self.assertEqual(did1, [("deadlock_ready", "gpu-dl-1")])
        # Debounced: repeat ticks do NOT spam
        self.assertEqual(boardwatch.check_ready_deadlocks(h, wb_ready, now=1200.0), [])
        needs = [n for n in h.notifications()["items"] if n["level"] == "need"]
        self.assertEqual(len(needs), 1)
        self.assertIn("DEADLOCK_READY: gpu-dl-1", needs[0]["text"])
        # Cleared once acquired/removed
        wb_clear = {"available": True, "cards": [], "jobs": [], "watchdog": {"deadlock_ready": []}}
        self.assertEqual(boardwatch.check_ready_deadlocks(h, wb_clear, now=1250.0), [("deadlock_cleared", "gpu-dl-1")])

    def test_host_pressure_two_sided_hysteresis_blocks_placement_and_recovers(self):
        import json
        from switchboard import jobs

        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        cfg = {"hosts": [{"name": "node-b", "ssh": None, "order": 1, "desktop": True,
                          "reserve": {"cores": 2, "ram_gib": 4}}],
               "jobs": {"display_gpu": "fallback", "priority_projects": []}}

        def mk_rows(avail_mib, swap_used=0, swap_total=8192):
            return {"node-b": {"ok": 1, "doc": {
                "hostname": "host-b",
                "cpu": {"cores": 16, "threads": 32, "load": [1.0, 1.0, 1.0]},
                "memory": {"total_mib": 64000, "available_mib": avail_mib,
                           "swap_total_mib": swap_total, "swap_used_mib": swap_used},
                "gpus": [{"uuid": "U3", "name": "RTX", "vram_total_mib": 24576, "vram_free_mib": 22000}],
            }}}

        # 1. Low RAM (<4 GiB) trips pressure gate once
        self.assertEqual(boardwatch.check_host_pressure(h, cfg, mk_rows(3000), now=1000.0),
                         [("pressure_tripped", "node-b")])
        self.assertTrue(h._host_pressure["node-b"]["tripped"])
        # Placement onto node-b is paused while tripped
        jrows = {"node-b": {"name": "node-b", "ok": 1, "error": None,
                            "doc": json.dumps(mk_rows(6000)["node-b"]["doc"])}}
        placed_h, _, why = jobs.place(h, cfg, {"id": "j1", "project": "chem", "threads": 2, "mem_mib": 1024,
                                               "gpu_mib": None, "host_pref": "node-b"}, jrows)
        self.assertIsNone(placed_h)
        self.assertIn("host pressure tripped", why)
        # 2. Deadband (6 GiB, between T_lo=4 and T_hi=8) stays tripped, zero repeat alerts
        self.assertEqual(boardwatch.check_host_pressure(h, cfg, mk_rows(6000), now=1030.0), [])
        self.assertTrue(h._host_pressure["node-b"]["tripped"])
        needs = [n for n in h.notifications()["items"] if n["level"] == "need"]
        self.assertEqual(len(needs), 1)
        self.assertIn("HOST_PRESSURE on node-b", needs[0]["text"])
        # 3. Recovery above T_hi (10 GiB) clears pressure and restores placement
        self.assertEqual(boardwatch.check_host_pressure(h, cfg, mk_rows(10240), now=1100.0),
                         [("pressure_cleared", "node-b")])
        self.assertFalse(h._host_pressure["node-b"]["tripped"])
        jrows_ok = {"node-b": {"name": "node-b", "ok": 1, "error": None,
                               "doc": json.dumps(mk_rows(10240)["node-b"]["doc"])}}
        placed_h, _, _ = jobs.place(h, cfg, {"id": "j1", "project": "chem", "threads": 2, "mem_mib": 1024,
                                             "gpu_mib": None, "host_pref": "node-b"}, jrows_ok)
        self.assertEqual(placed_h["name"], "node-b")

    def test_running_lockup_watchdog_tracks_tuple_and_alerts_once(self):
        from switchboard.store import iso_from_epoch

        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        h.s.upsert_project({"id": "alpha", "name": "Alpha"})
        h.s.add_agent({"id": "a1", "project": "alpha", "title": "a1", "provider": "claude", "account": "one",
                       "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
        t0 = 10000.0
        h.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,hours,"
              "state,cpu_s,created_at,started_at) VALUES('job-lk','train-1','alpha','a1','node-b','sb-job-lk.service',"
              "'/tmp','[\"python3\"]',4,4096,24000,'U3',2,'running',100.0,?,?)",
              (iso_from_epoch(t0 - 1200), iso_from_epoch(t0 - 1200)))
        rows_idle = {"node-b": {"ok": 1, "doc": {"gpus": [{"uuid": "U3", "util_pct": 0}]}}}
        # Initial observation records baseline
        self.assertEqual(boardwatch.check_running_lockups(h, CFG, rows_idle, now=t0, log_age_fn=lambda *a: 1200.0), [])
        # Active GPU util suppresses lockup
        rows_busy = {"node-b": {"ok": 1, "doc": {"gpus": [{"uuid": "U3", "util_pct": 85}]}}}
        self.assertEqual(boardwatch.check_running_lockups(h, CFG, rows_busy, now=t0 + 60, log_age_fn=lambda *a: 1200.0), [])
        # Quiet for LOCKUP_WINDOW_S with stale log -> emits ONE LOCKUP alert
        did = boardwatch.check_running_lockups(h, CFG, rows_idle, now=t0 + 60 + boardwatch.LOCKUP_WINDOW_S + 5,
                                               log_age_fn=lambda *a: 1200.0)
        self.assertEqual(did, [("running_lockup", "job-lk")])
        # Debounced on next tick
        self.assertEqual(boardwatch.check_running_lockups(h, CFG, rows_idle, now=t0 + 60 + boardwatch.LOCKUP_WINDOW_S + 60,
                                                          log_age_fn=lambda *a: 1200.0), [])
        needs = [n for n in h.notifications()["items"] if n["level"] == "need"]
        self.assertEqual(len(needs), 1)
        self.assertIn("LOCKUP: job-lk", needs[0]["text"])
        # Resuming CPU activity clears lockup
        h.s.x("UPDATE jobs SET cpu_s=125.0 WHERE id='job-lk'")
        self.assertEqual(boardwatch.check_running_lockups(h, CFG, rows_idle, now=t0 + 60 + boardwatch.LOCKUP_WINDOW_S + 120,
                                                          log_age_fn=lambda *a: 5.0), [("lockup_cleared", "job-lk")])


if __name__ == "__main__":
    unittest.main()
