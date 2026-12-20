"""Deterministic autopilot archival, runaway guards, sandboxed local fallback, and Usage-Credit Guard tests.
Run: python3 -m unittest tests.test_autopilot
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbauto-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_WORKSPACE"] = os.path.join(TMP, "ws")
os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)

from switchboard import autopilot, barrier, chains, discovery, hosts, jobs  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, now  # noqa: E402


class FakeTerminals:
    """Minimal terminal manager stub to verify credit_guard hold/exit/unhold behavior."""

    def __init__(self, running_ids=()):
        self._running = set(running_ids)
        self.held = set()
        self.exited = []

    def running(self, aid):
        return aid in self._running

    def hold(self, aid, on=True):
        if on:
            self.held.add(aid)
        else:
            self.held.discard(aid)

    def exit_cli(self, aid, wait=True):
        self.exited.append((aid, wait))
        self._running.discard(aid)


class AutopilotTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        os.environ["SB_STATE"] = os.path.join(self.dir, "state")
        self.hub = Hub(Store(os.path.join(self.dir, "hub.db")))
        self.hub.s.upsert_project({"id": "switchboard", "name": "Switchboard"})
        self.hub.s.upsert_project({"id": "chemistry", "name": "Chemistry"})
        self.hub.s.upsert_project({"id": "atlas", "name": "Atlas"})
        self.hub.s.add_agent({
            "id": "sb-lead", "project": "switchboard", "title": "Lead",
            "provider": "antigravity", "account": "antigravity", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hub.s.add_agent({
            "id": "other-sb-agy", "project": "switchboard", "title": "Helper",
            "provider": "antigravity", "account": "antigravity", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hub.s.add_agent({
            "id": "worker-1", "project": "chemistry", "title": "Chem",
            "provider": "antigravity", "account": "antigravity-two", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hub.s.add_agent({
            "id": "already-paused-agy", "project": "atlas", "title": "Paused",
            "provider": "antigravity", "account": "antigravity", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle", "paused": 1,
        })
        self.hub.s.add_agent({
            "id": "claude-worker", "project": "chemistry", "title": "Claude",
            "provider": "claude", "account": "claude", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hosts_cfg = {
            "hosts": [
                {"name": "gpu-node", "ssh": "compute-host-1", "desktop": False, "order": 1, "reserve": {"cores": 1, "ram_gib": 16}, "labels": []},
                {"name": "local-box", "ssh": None, "desktop": True, "order": 2, "reserve": {"cores": 1, "ram_gib": 8}, "labels": []},
            ],
            "jobs": {"display_gpu": "avoid"},
            "budgets": {},
        }

    def test_archive_job_saves_log_hashes_local_artifact_skips_box_and_mirrors_g4(self):
        # Create a real local artifact and a mock G4 SQLite queue DB
        art = os.path.join(self.dir, "metrics.json")
        payload = b'{"loss": 0.123, "epochs": 5}\n'
        with open(art, "wb") as f:
            f.write(payload)
        expected_sha = hashlib.sha256(payload).hexdigest()

        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
            "hours,state,exit_code,lane,adopted,created_at,started_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
            ("job-arch-1", "eval-run", "chemistry", "worker-1", "gpu-node", "sb-job-job-arch-1.service",
             self.dir, json.dumps(["python3", "eval.py", "--out", art]), 2, 4096, 8000, None,
             2.0, "finished", 0, "work", now(), now(), now()),
        )

        # Mock G4 SQLite DB with one completed row
        g4_db = os.path.join(self.dir, "g4.sqlite")
        conn = sqlite3.connect(g4_db)
        conn.execute(
            "CREATE TABLE tasks (task_key TEXT, target_pool TEXT, work_item TEXT, state TEXT, "
            "claimed_by_slot TEXT, result_path TEXT, last_error TEXT, updated_utc TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)",
            ("blackwell928-soak-2h-05", "colab-g4", "soak-05", "completed", "slot-1", art, None, now()),
        )
        conn.commit()
        conn.close()

        log_output = f"2026-11-27T19:00:00Z wrote {art}\n2026-11-27T19:00:01Z skipped /data/archive/Box/never_touch.json\n"
        tmp_re = re.compile(r"(/(?:tmp|mnt|home)/[A-Za-z0-9_./-]+\.(?:json|log))\b")
        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(hosts, "run_on", return_value=(0, log_output, "")), \
                mock.patch.object(autopilot, "ARTIFACT_PATH_RE", tmp_re):
            archived = autopilot.archive_completed_jobs(self.hub, g4_db_path=g4_db)
            self.assertEqual(set(archived), {"job-arch-1", "g4:blackwell928-soak-2h-05:completed"})
            # Second pass must be idempotent (no duplicates)
            self.assertEqual(autopilot.archive_completed_jobs(self.hub, g4_db_path=g4_db), [])

        res = autopilot.results(self.hub, limit=10)["results"]
        by_id = {r["job_id"]: r for r in res}
        self.assertIn("job-arch-1", by_id)
        self.assertTrue(os.path.isfile(by_id["job-arch-1"]["log_path"]))
        self.assertEqual(len(by_id["job-arch-1"]["artifacts"]), 1)
        self.assertEqual(by_id["job-arch-1"]["artifacts"][0]["sha256"], expected_sha)
        # Never touches blocked artifact prefixes when configured
        with mock.patch.dict(os.environ, {"SB_BLOCKED_ARTIFACT_PREFIXES": "/tmp/blocked_archive"}):
            self.assertTrue(autopilot._is_box_path("/tmp/blocked_archive/foo.json"))
            self.assertTrue(autopilot._is_box_path("/tmp/blocked_archive"))
            self.assertFalse(autopilot._is_box_path("/tmp/other/foo.json"))
        # Ledger file exists and has 2 JSONL entries
        with open(autopilot.ledger_path(), encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()]
        self.assertEqual(len(lines), 2)

    def test_validate_decision_enforces_strict_allowlist_and_blocks_rogue_actions(self):
        # Rogue shell/edit/delete actions MUST be rejected to noop
        for bad in (
            '{"action": "run_command", "target_id": "rm -rf /", "reason": "cleanup"}',
            '{"action": "edit_file", "target_id": "train.py", "reason": "fix bug"}',
            '{"action": "delete_file", "target_id": "/data/archive/a.pt", "reason": "space"}',
            'not json at all',
            '',
        ):
            v = autopilot.validate_decision(bad, allowed_job_id="job-1", allowed_chain_id=7)
            self.assertEqual(v["action"], "noop", bad)
            self.assertTrue(v["rejected"], bad)

        # Mismatched target_id MUST be rejected
        v = autopilot.validate_decision('{"action":"stop_runaway","target_id":"job-999","reason":"hung"}',
                                        allowed_job_id="job-1")
        self.assertEqual(v["action"], "noop")
        self.assertTrue(v["rejected"])

        # Deterministic code/disk/OOM errors MUST NEVER allow retry_chain
        for err_log in ("SyntaxError: invalid syntax", "FileNotFoundError: missing.csv",
                        "OSError: [Errno 28] No space left on device", "torch.OutOfMemoryError: CUDA out of memory"):
            v = autopilot.validate_decision('{"action":"retry_chain","target_id":7,"reason":"try again"}',
                                            allowed_chain_id=7, log_text=err_log)
            self.assertEqual(v["action"], "noop", err_log)
            self.assertTrue(v["rejected"], err_log)

        # Valid bounded actions pass
        v_stop = autopilot.validate_decision(
            '```json\n{"action":"stop_runaway","target_id":"job-1","reason":"deadlocked for 60m"}\n```',
            allowed_job_id="job-1",
        )
        self.assertEqual(v_stop["action"], "stop_runaway")
        self.assertFalse(v_stop["rejected"])

        v_retry = autopilot.validate_decision(
            '{"action":"retry_chain","target_id":7,"reason":"transient ssh timeout"}',
            allowed_chain_id=7, log_text="ssh: connect to host gpu-node port 22: Connection timed out",
        )
        self.assertEqual(v_retry["action"], "retry_chain")
        self.assertFalse(v_retry["rejected"])

    def test_credit_guard_darkens_all_except_neon_lead_and_restores_cleanly(self):
        fake_t = FakeTerminals(running_ids={"sb-lead", "other-sb-agy", "worker-1", "claude-worker"})
        self.hub.t = fake_t

        # Initially inactive: nobody blocked
        for aid in ("sb-lead", "other-sb-agy", "worker-1", "claude-worker"):
            self.assertFalse(autopilot.credit_blocked(self.hub.s, self.hub.s.agent(aid)), aid)

        # Engage via credit_guard='on' with explicit allowed agent
        autopilot.set_settings(self.hub.s, {"credit_guard": "on", "credit_allowed_agents": ["sb-lead"]})
        st = autopilot.sync_credit_guard(self.hub)
        time.sleep(0.05)  # allow daemon exit_cli thread to record

        self.assertTrue(st["active"])
        # ONLY sb-lead (Antigravity) and claude-worker (non-Antigravity) remain unblocked
        self.assertFalse(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("sb-lead")))
        self.assertFalse(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("claude-worker")))
        # ALL other Antigravity agents (even another switchboard agent & chemistry agent) are blocked & paused
        self.assertTrue(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("worker-1")))
        self.assertTrue(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("other-sb-agy")))
        self.assertTrue(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("already-paused-agy")))
        self.assertEqual(self.hub.s.agent("sb-lead")["paused"], 0)
        self.assertEqual(self.hub.s.agent("claude-worker")["paused"], 0)
        self.assertEqual(self.hub.s.agent("worker-1")["paused"], 1)
        self.assertEqual(self.hub.s.agent("other-sb-agy")["paused"], 1)
        # Running darkened agents were held and exited; sb-lead & claude-worker were untouched
        self.assertEqual(fake_t.held, {"worker-1", "other-sb-agy"})
        self.assertEqual({aid for aid, _ in fake_t.exited}, {"worker-1", "other-sb-agy"})
        # already-paused-agy was already paused before Credit Guard -> not in paused_agents list
        self.assertEqual(set(st["paused_agents"]), {"worker-1", "other-sb-agy"})

        # Release via credit_guard='off' -> restores ONLY agents Credit Guard paused
        autopilot.set_settings(self.hub.s, {"credit_guard": "off"})
        rel = autopilot.sync_credit_guard(self.hub)
        self.assertFalse(rel["active"])
        self.assertEqual(set(rel["restored"]), {"worker-1", "other-sb-agy"})
        self.assertEqual(self.hub.s.agent("worker-1")["paused"], 0)
        self.assertEqual(self.hub.s.agent("other-sb-agy")["paused"], 0)
        self.assertEqual(self.hub.s.agent("already-paused-agy")["paused"], 1)
        self.assertEqual(fake_t.held, set())
        self.assertFalse(autopilot.credit_blocked(self.hub.s, self.hub.s.agent("worker-1")))

    def test_auto_credit_guard_engages_on_google_exhaustion_and_never_auto_releases(self):
        fake_t = FakeTerminals(running_ids={"sb-lead", "worker-1"})
        self.hub.t = fake_t
        fake_accts = [
            {"name": "antigravity", "kind": "antigravity"},
            {"name": "antigravity-two", "kind": "antigravity"},
        ]
        # Room available (87% < 98%) -> stays off
        use_ok = {
            "antigravity": {"limits": [{"key": "week", "used": 95}]},
            "antigravity-two": {"limits": [{"key": "week", "used": 87}]},
        }
        # Graceful drain-to-zero: 99% still has 1% base tokens remaining -> stays off
        use_draining = {
            "antigravity": {"limits": [{"key": "week", "used": 100}]},
            "antigravity-two": {"limits": [{"key": "week", "used": 99}]},
        }
        # Exhausted (both at 100% -> 0% remaining) -> auto-engages
        use_exhausted = {
            "antigravity": {"limits": [{"key": "week", "used": 100}]},
            "antigravity-two": {"limits": [{"key": "week", "used": 100}]},
        }
        with mock.patch.object(discovery, "accounts", return_value=fake_accts):
            st1 = autopilot.sync_credit_guard(self.hub, use=use_ok)
            self.assertFalse(st1.get("active"))
            st1b = autopilot.sync_credit_guard(self.hub, use=use_draining)
            self.assertFalse(st1b.get("active"))
            st2 = autopilot.sync_credit_guard(self.hub, use=use_exhausted)
            self.assertTrue(st2.get("active"))
            self.assertEqual(self.hub.s.agent("worker-1")["paused"], 1)
            # Even if quota later reads ok again, auto mode NEVER auto-releases without owner credits-off
            st3 = autopilot.sync_credit_guard(self.hub, use=use_ok)
            self.assertTrue(st3.get("active"))

    def test_check_runaways_saves_log_before_stopping_and_skips_protected_and_keepers(self):
        old_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5 * 3600))
        for jid, name, adopted, protected in (
            ("job-overtime", "train-step", 0, 0),
            ("job-adopted", "external-run", 1, 0),
            ("job-protected", "important-run", 0, 1),
            ("job-keeper", "fleet928-g4-keeper-v3", 0, 0),
        ):
            self.hub.s.x(
                "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
                "hours,state,lane,adopted,protected,created_at,started_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running','work',?,?,?,?)",
                (jid, name, "chemistry", "worker-1", "gpu-node", f"sb-job-{jid}.service",
                 self.dir, '["python3","x.py"]', 1, 2048, 0, None, 1.0, adopted, protected, old_start, old_start),
            )

        stopped = []

        def fake_stop(hub, jid, by, reason=""):
            stopped.append((jid, by, reason))
            hub.s.x("UPDATE jobs SET state='stopped', reason=? WHERE id=?", (reason, jid))

        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(hosts, "run_on", return_value=(0, "last line before stop\n", "")), \
                mock.patch.object(jobs, "stop", side_effect=fake_stop):
            acts = autopilot.check_runaways(self.hub, use_local_fallback=False)

        self.assertEqual([a["job_id"] for a in acts], ["job-overtime"])
        self.assertEqual([s[0] for s in stopped], ["job-overtime"])
        self.assertTrue(os.path.isfile(acts[0]["log_path"]))
        self.assertIn("last line before stop", open(acts[0]["log_path"]).read())

    def test_barrier_allows_read_only_autopilot_and_blocks_agent_writes(self):
        self.assertTrue(barrier.agent_may("GET", "/api/autopilot"))
        self.assertTrue(barrier.agent_may("GET", "/api/autopilot/results"))
        self.assertFalse(barrier.agent_may("POST", "/api/autopilot"))
        self.assertFalse(barrier.agent_may("POST", "/api/autopilot/run"))

    def test_terminals_launch_block_honors_credit_guard(self):
        from switchboard.terminals import Terminals
        t = Terminals(self.hub.s)
        agent_chem = self.hub.s.agent("worker-1")
        agent_lead = self.hub.s.agent("sb-lead")
        self.assertIsNone(t.launch_block(agent_chem))
        self.assertIsNone(t.launch_block(agent_lead))
        # Engage Credit Guard -> worker-1 is blocked from launching; sb-lead is allowed
        autopilot.set_settings(self.hub.s, {"credit_guard": "on"})
        autopilot.sync_credit_guard(self.hub)
        # Re-read agent records after Credit Guard engaged
        self.assertIn("Credit Guard", t.launch_block(self.hub.s.agent("worker-1")) or "")
        self.assertIsNone(t.launch_block(self.hub.s.agent("sb-lead")))

    def test_remote_driver_ssh_child_exempt_from_stall_kill_and_sends_advisory(self):
        self.hub.s.add_agent({
            "id": "demo-lead", "project": "demo", "title": "Demo Lead",
            "provider": "antigravity", "account": "antigravity", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hub.s.upsert_project({"id": "demo", "name": "Demo", "lead": "demo-lead"})
        start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600))
        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
            "hours,state,lane,adopted,protected,no_stall_kill,cpu_s,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running','work',0,0,0,1.2,?,?)",
            ("job-ssh-1", "remote-sweep-vast", "demo", "worker-1", "local",
             "sb-job-job-ssh-1.service", self.dir, '["python3","vast_driver.py"]', 1, 2048, 0, None,
             8.0, start_iso, start_iso),
        )
        st = self.hub.__dict__.setdefault("_autopilot_state", {})
        st["job_progress"] = {"job-ssh-1": {"cpu_s": 1.2, "last_active_ts": time.time() - 95 * 60,
                                            "triaged_at": 0.0, "log_sig": "same", "log_checked_at": time.time(),
                                            "remote_warned_at": 0.0}}
        stopped = []
        with mock.patch.object(autopilot, "_log_progress", return_value=(time.time() - 95 * 60, "same")), \
                mock.patch.object(autopilot, "_active_remote_children", return_value=["ssh"]), \
                mock.patch.object(jobs, "stop", side_effect=lambda *a, **kw: stopped.append(a)):
            acts = autopilot.check_runaways(self.hub, use_local_fallback=False)
        self.assertEqual(stopped, [])
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["kind"], "remote_driver_exempt")
        self.assertEqual(acts[0]["remote_procs"], ["ssh"])
        woken = {r["to_agent"] for r in self.hub.s.q("SELECT to_agent, body FROM messages WHERE body LIKE '%AUTOPILOT REMOTE CHECK%'")}
        self.assertEqual(woken, {"worker-1", "demo-lead"})

    def test_advancing_log_output_resets_stall_timer(self):
        start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 3600))
        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
            "hours,state,lane,adopted,protected,no_stall_kill,cpu_s,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running','work',0,0,0,0.5,?,?)",
            ("job-log-1", "light-driver", "demo", "worker-1", "local",
             "sb-job-job-log-1.service", self.dir, '["python3","driver.py"]', 1, 2048, 0, None,
             8.0, start_iso, start_iso),
        )
        st = self.hub.__dict__.setdefault("_autopilot_state", {})
        st["job_progress"] = {"job-log-1": {"cpu_s": 0.5, "last_active_ts": time.time() - 95 * 60,
                                            "triaged_at": 0.0, "log_sig": "old-sig", "log_checked_at": time.time(),
                                            "remote_warned_at": 0.0}}
        stopped = []
        with mock.patch.object(autopilot, "_log_progress", return_value=(time.time() - 30, "new-sig")), \
                mock.patch.object(autopilot, "_active_remote_children", return_value=[]), \
                mock.patch.object(jobs, "stop", side_effect=lambda *a, **kw: stopped.append(a)):
            acts = autopilot.check_runaways(self.hub, use_local_fallback=False)
        self.assertEqual(stopped, [])
        self.assertEqual(acts, [])
        self.assertEqual(st["job_progress"]["job-log-1"]["log_sig"], "new-sig")
        self.assertLess(time.time() - st["job_progress"]["job-log-1"]["last_active_ts"], 60)

    def test_no_stall_kill_flag_skips_stall_detector_but_keeps_overtime_cap(self):
        start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 3600))
        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
            "hours,state,lane,adopted,protected,no_stall_kill,cpu_s,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running','work',0,0,1,0.5,?,?)",
            ("job-nsk-1", "remote-eval", "demo", "worker-1", "local",
             "sb-job-job-nsk-1.service", self.dir, '["python3","remote.py"]', 1, 2048, 0, None,
             8.0, start_iso, start_iso),
        )
        st = self.hub.__dict__.setdefault("_autopilot_state", {})
        st["job_progress"] = {"job-nsk-1": {"cpu_s": 0.5, "last_active_ts": time.time() - 120 * 60,
                                            "triaged_at": 0.0, "log_sig": "same", "log_checked_at": time.time(),
                                            "remote_warned_at": 0.0}}
        stopped = []
        with mock.patch.object(autopilot, "_log_progress", return_value=(time.time() - 120 * 60, "same")), \
                mock.patch.object(autopilot, "_active_remote_children", return_value=[]), \
                mock.patch.object(jobs, "stop", side_effect=lambda *a, **kw: stopped.append(a)):
            acts = autopilot.check_runaways(self.hub, use_local_fallback=False)
        self.assertEqual(stopped, [])
        self.assertEqual(acts, [])

    def test_autopilot_kill_wakes_owning_agent_and_project_lead_with_live_vast_warning(self):
        self.hub.s.add_agent({
            "id": "demo-lead", "project": "demo", "title": "Demo Lead",
            "provider": "antigravity", "account": "antigravity", "mode": "terminal",
            "session_id": None, "cwd": self.dir, "state": "idle",
        })
        self.hub.s.upsert_project({"id": "demo", "name": "Demo", "lead": "demo-lead"})
        start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600))
        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,"
            "hours,state,lane,adopted,protected,no_stall_kill,cpu_s,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'running','work',0,0,0,0.5,?,?)",
            ("job-wedged-1", "wedged-vast-job", "demo", "worker-1", "local",
             "sb-job-job-wedged-1.service", self.dir, '["python3","hang.py"]', 1, 2048, 0, None,
             8.0, start_iso, start_iso),
        )
        st = self.hub.__dict__.setdefault("_autopilot_state", {})
        st["job_progress"] = {"job-wedged-1": {"cpu_s": 0.5, "last_active_ts": time.time() - 95 * 60,
                                               "triaged_at": 0.0, "log_sig": "same", "log_checked_at": time.time(),
                                               "remote_warned_at": 0.0}}
        self.hub.vast._external_instances = [
            {"id": 63495230, "gpu_name": "B300", "num_gpus": 2, "dph": 10.23, "gpu_util": 0.0, "label": "exp-sweep"}
        ]
        woke_vast = []
        self.hub.vast.wake = lambda: woke_vast.append(True)
        stopped = []

        def fake_stop(hub, jid, by, reason=""):
            stopped.append((jid, by, reason))
            hub.s.x("UPDATE jobs SET state='stopped', reason=? WHERE id=?", (reason, jid))

        with mock.patch.object(hosts, "load_config", return_value=self.hosts_cfg), \
                mock.patch.object(hosts, "run_on", return_value=(0, "hung line\n", "")), \
                mock.patch.object(autopilot, "_log_progress", return_value=(time.time() - 95 * 60, "same")), \
                mock.patch.object(autopilot, "_active_remote_children", return_value=[]), \
                mock.patch.object(jobs, "stop", side_effect=fake_stop):
            acts = autopilot.check_runaways(self.hub, use_local_fallback=False)

        self.assertEqual([s[0] for s in stopped], ["job-wedged-1"])
        self.assertEqual(len(acts), 1)
        self.assertEqual(set(acts[0]["woken"]), {"worker-1", "demo-lead"})
        self.assertTrue(woke_vast)
        msgs = self.hub.s.q("SELECT to_agent, body FROM messages WHERE body LIKE '%AUTOPILOT JOB STOPPED%'")
        self.assertEqual({m["to_agent"] for m in msgs}, {"worker-1", "demo-lead"})
        for m in msgs:
            self.assertIn("job-wedged-1", m["body"])
            self.assertIn("63495230", m["body"])
            self.assertIn("$10.23/h", m["body"])


if __name__ == "__main__":
    unittest.main()
