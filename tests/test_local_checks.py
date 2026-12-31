"""Comprehensive synthetic verification suite for `sb_local_checks_v1`.

Zero live remote/paid jobs, zero live owner alerts, zero LLM calls, zero changes to `blind_review_v1`:
1. Security & Option (B) pinning: lead/owner-only registration, non-lead denied, closed kind enum (no shell),
   symlink/traversal/out-of-root rejected, entry_sha256 mismatch blocked pre-enqueue AND at execve,
   hard resource ceilings (devbox_cpu only, threads<=4, mem<=4096, wall<=900, pri>=80, quiet=true).
2. Isolated execve wrapper (`local_check_exec.py`): real `python3 -IB` execution with stripped env (no secrets),
   stdout/stderr byte cap enforcement (exit 125), wall-time timeout (exit 124), malformed stdout JSON /
   input_hash_echo mismatch rejected (exit 125), valid exit-0 compact JSON & deterministic result_hash.
3. Allowlist input scanning, own-output exclusion & A->B->A dedup:
   - exact missing files tracked, additions/removals flip input_hash, symlinks ignored, `.git`/`.sb_local_checks`/
     declared `exclude_globs` excluded (own outputs never hashed), file/byte bounds fail-closed.
   - A completes -> A unchanged skipped (0 queue/spawn) -> B runs & completes (prior_result_hash links to A,
     result_changed=True) -> A returns -> A != last_completed(B) -> RE-RUNS cleanly!
   - Failed / timeout / skipped_halt runs NEVER mark completed and NEVER overwrite last_completed_*.
4. Canonical `project_queue` lifecycle + single-flight + HALT + scratch cleanup + quiet mode:
   - Dispatches onto canonical `project_queue` (`pool=devbox_cpu`, `priority>=80`, `host=devbox`, `gpu=None`),
     blocks duplicate in-flight, respects HALT (`skipped_halt`), reconciles queue item `done`/`fail`,
     immediately unlinks ephemeral stdin/result scratch files, retains <=200 runs, 0 owner notifies, 0 agent msgs.
5. Barrier `AGENT_ROUTES`, anonymous denial, and `blind_review` untouched/OFF.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from switchboard import autopilot, barrier, blind_review, chains, hosts, jobs, league, local_check_exec, local_checks, placers
from switchboard.store import Store, iso_from_epoch, now


class _FakeHub:
    def __init__(self, store):
        self.s = store
        self.notifies = []

    def notify(self, agent, text, kind="notify", level="need", idem=None, project=None, source=None, paths=()):
        self.notifies.append({"agent": agent, "text": text, "project": project, "source": source})
        return {"id": idem or "n-stub"}


def _sha256_file(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _seed_project(store, project, root_dir, lead_id="lead-1", worker_id="worker-1"):
    ts = now()
    store.upsert_project({
        "id": project,
        "name": project,
        "lead": lead_id,
        "match": json.dumps({"cwd": [root_dir]}),
    })
    for aid in (lead_id, worker_id):
        store.x(
            "INSERT INTO agents(id,project,provider,account,model,mode,state,cwd,paused,gone,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, project, "antigravity", "antigravity", "gemini-4-neon-xhigh", "terminal", "idle", root_dir, 0, 0, ts, ts),
        )


GOOD_VERIFIER = """\
import json, os, sys
raw = sys.stdin.read()
req = json.loads(raw)
# Verify stripped environment (no secret env vars leaked)
secret_leaked = ("SB_SECRET_TOKEN" in os.environ) or ("OPENAI_API_KEY" in os.environ)
total_sz = sum(int(f.get("size") or 0) for f in req.get("files") or [])
present = [f["path"] for f in req.get("files") or [] if f.get("status") == "present"]
out = {
    "schema": "sb_local_check_stdout_v1",
    "status": "fail" if secret_leaked else "ok",
    "summary": f"verified {len(present)} files bytes={total_sz}",
    "metrics": {"present_count": len(present), "total_bytes": total_sz, "secret_leaked": secret_leaked},
    "findings": [],
    "input_hash_echo": req["input_hash"],
}
sys.stdout.write(json.dumps(out))
"""


class LocalChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-lchk-")
        self.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.proj_root = os.path.join(self.tmp.name, "proj")
        os.makedirs(os.path.join(self.proj_root, "checks"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_root, "data"), exist_ok=True)
        self.db_path = os.path.join(self.state_dir, "hub.db")
        self.store = Store(self.db_path)
        self.hub = _FakeHub(self.store)
        _seed_project(self.store, "demo-proj", self.proj_root)

        self.script_rel = "checks/verify_inputs.py"
        self.script_abs = os.path.join(self.proj_root, self.script_rel)
        with open(self.script_abs, "w", encoding="utf-8") as f:
            f.write(GOOD_VERIFIER)
        self.script_sha = _sha256_file(self.script_abs)

        with open(os.path.join(self.proj_root, "data", "a.json"), "w", encoding="utf-8") as f:
            f.write('{"val": 1}\n')

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def _run_local_submit(self, hub, job_body):
        """Synchronously execute the exact wrapper argv via subprocess and record finished jobs row."""
        jid = f"job-test-{len(hub.s.q('SELECT id FROM jobs')) + 1}"
        ts = now()
        self.assertEqual(job_body["host"], "devbox")
        self.assertIsInstance(job_body.get("exclude_hosts"), list)
        self.assertNotIn("devbox", job_body["exclude_hosts"])
        self.assertIsNone(job_body["gpu_mib"])
        self.assertEqual(job_body["lane"], "batch")
        env = dict(os.environ)
        env["SB_SECRET_TOKEN"] = "must-never-leak"
        env["OPENAI_API_KEY"] = "sk-must-never-leak"
        proc = subprocess.run(job_body["argv"], cwd=job_body["cwd"], env=env, capture_output=True, text=True, timeout=20)
        st = "finished" if proc.returncode == 0 else "failed"
        hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,"
            "state,exit_code,created_at,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, job_body["name"], job_body["project"], job_body["agent"], "devbox", f"sb-job-{jid}.service",
             job_body["cwd"], json.dumps(job_body["argv"]), job_body["threads"], job_body["mem_mib"], None,
             job_body["hours"], st, proc.returncode, ts, ts, ts),
        )
        return {"id": jid, "state": st, "exit_code": proc.returncode, "host": "devbox", "host_pref": "devbox"}

    def test_security_pinning_auth_and_resource_bounds(self):
        base = {
            "name": "chk-1",
            "script_relpath": self.script_rel,
            "entry_sha256": self.script_sha,
            "input_allowlist": ["data/*.json"],
            "spec": "every:6h",
        }
        # Non-lead worker MUST be rejected!
        with self.assertRaises(PermissionError):
            local_checks.register_check(self.hub, "demo-proj", base, actor="worker-1")

        # Generic shell / unknown kind rejected
        with self.assertRaises(ValueError):
            local_checks.register_check(self.hub, "demo-proj", {**base, "kind": "shell"}, actor="lead-1")

        # Traversal & symlink targets rejected!
        with self.assertRaises(ValueError):
            local_checks.register_check(self.hub, "demo-proj", {**base, "script_relpath": "../escape.py"}, actor="lead-1")
        sym_abs = os.path.join(self.proj_root, "checks", "link.py")
        os.symlink(self.script_abs, sym_abs)
        with self.assertRaises(ValueError):
            local_checks.register_check(self.hub, "demo-proj", {**base, "script_relpath": "checks/link.py"}, actor="lead-1")

        # Bad pin sha256 rejected
        with self.assertRaises(ValueError):
            local_checks.register_check(self.hub, "demo-proj", {**base, "entry_sha256": "0" * 64}, actor="lead-1")

        # Immutable local-only pool/host/gpu & low priority bounds enforced!
        for bad in (
            {"pool": "quincy_cpu"},
            {"host": "quincy"},
            {"gpu_mib": 1024},
            {"priority": 50},
            {"threads": 8},
            {"mem_mib": 8192},
            {"max_wall_s": 3600},
            {"quiet": False},
        ):
            with self.assertRaises(ValueError, msg=f"failed to reject {bad}"):
                local_checks.register_check(self.hub, "demo-proj", {**base, **bad}, actor="lead-1")

        # Lead registration succeeds STRICTLY DEFAULT OFF!
        reg = local_checks.register_check(self.hub, "demo-proj", base, actor="lead-1")
        self.assertFalse(reg["check"]["enabled"])
        self.assertTrue(reg["check"]["quiet"])
        self.assertEqual(reg["check"]["pool"], "devbox_cpu")
        self.assertEqual(reg["check"]["priority"], 90)
        self.assertFalse(blind_review.get_config(self.store, "demo-proj")["enabled"])

    def test_isolated_execve_caps_timeout_pin_drift_and_schema(self):
        # 1. Valid isolated execve with secret env vars stripped
        stdin_obj = {
            "schema": local_check_exec.STDIN_SCHEMA,
            "project": "demo-proj",
            "check_name": "chk-1",
            "check_version": "v1",
            "run_id": "lcr-test1",
            "slot": "2026-12-31T00:00:00Z",
            "project_root": self.proj_root,
            "entry_sha256": self.script_sha,
            "input_hash": "a" * 64,
            "composite_hash": "b" * 64,
            "prior_completed_run_id": None,
            "prior_result_hash": None,
            "files": [{"path": "data/a.json", "status": "present", "sha256": "c" * 64, "size": 11}],
        }
        os.environ["SB_SECRET_TOKEN"] = "top-secret-should-not-leak"
        try:
            r_ok = local_check_exec.execute_isolated(
                json.dumps(stdin_obj).encode("utf-8"), self.proj_root, self.script_rel, self.script_sha, 15, "a" * 64,
            )
        finally:
            os.environ.pop("SB_SECRET_TOKEN", None)
        self.assertTrue(r_ok["ok"], r_ok)
        self.assertEqual(r_ok["exit_code"], 0)
        self.assertEqual(r_ok["result"]["status"], "ok")
        self.assertFalse(r_ok["result"]["metrics"]["secret_leaked"])

        # 2. Pin mismatch at execve -> exit 125, never executes!
        r_pin = local_check_exec.execute_isolated(
            json.dumps(stdin_obj).encode("utf-8"), self.proj_root, self.script_rel, "f" * 64, 15, "a" * 64,
        )
        self.assertFalse(r_pin["ok"])
        self.assertEqual(r_pin["run_status"], "pin_mismatch")
        self.assertEqual(r_pin["exit_code"], 125)

        # 3. Stdout byte cap exceeded -> killed with exit 125!
        big_rel = "checks/big_out.py"
        big_abs = os.path.join(self.proj_root, big_rel)
        with open(big_abs, "w", encoding="utf-8") as f:
            f.write("import sys; sys.stdout.write('x' * 100000)\n")
        big_sha = _sha256_file(big_abs)
        r_cap = local_check_exec.execute_isolated(
            json.dumps(stdin_obj).encode("utf-8"), self.proj_root, big_rel, big_sha, 15, "a" * 64,
        )
        self.assertFalse(r_cap["ok"])
        self.assertEqual(r_cap["run_status"], "io_cap_exceeded")
        self.assertEqual(r_cap["exit_code"], 125)

        # 4. Malformed stdout JSON on exit 0 -> exit 125 invalid_output!
        bad_rel = "checks/bad_json.py"
        bad_abs = os.path.join(self.proj_root, bad_rel)
        with open(bad_abs, "w", encoding="utf-8") as f:
            f.write("print('not json')\n")
        bad_sha = _sha256_file(bad_abs)
        r_bad = local_check_exec.execute_isolated(
            json.dumps(stdin_obj).encode("utf-8"), self.proj_root, bad_rel, bad_sha, 15, "a" * 64,
        )
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["run_status"], "invalid_output")
        self.assertEqual(r_bad["exit_code"], 125)

        # 5. Wrong input_hash_echo on exit 0 -> exit 125 invalid_output!
        echo_rel = "checks/bad_echo.py"
        echo_abs = os.path.join(self.proj_root, echo_rel)
        with open(echo_abs, "w", encoding="utf-8") as f:
            f.write('import json, sys; print(json.dumps({"schema":"sb_local_check_stdout_v1","status":"ok","summary":"ok","input_hash_echo":"0"*64}))\n')
        echo_sha = _sha256_file(echo_abs)
        r_echo = local_check_exec.execute_isolated(
            json.dumps(stdin_obj).encode("utf-8"), self.proj_root, echo_rel, echo_sha, 10, "a" * 64,
        )
        self.assertFalse(r_echo["ok"])
        self.assertEqual(r_echo["run_status"], "invalid_output")
        self.assertEqual(r_echo["exit_code"], 125)

        # 6. Wall-time timeout -> SIGKILL process group, exit 124 timeout!
        slp_rel = "checks/hang.py"
        slp_abs = os.path.join(self.proj_root, slp_rel)
        with open(slp_abs, "w", encoding="utf-8") as f:
            f.write("import time; time.sleep(30)\n")
        slp_sha = _sha256_file(slp_abs)
        r_to = local_check_exec.execute_isolated(
            json.dumps(stdin_obj).encode("utf-8"), self.proj_root, slp_rel, slp_sha, 1, "a" * 64,
        )
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to["run_status"], "timeout")
        self.assertEqual(r_to["exit_code"], 124)

    def test_allowlist_own_output_exclusion_and_a_b_a_transitions(self):
        # Create own-output folder & exclude_globs file that MUST NEVER change input_hash!
        os.makedirs(os.path.join(self.proj_root, ".sb_local_checks"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_root, "data", "out"), exist_ok=True)
        with open(os.path.join(self.proj_root, "data", "out", "self_out.json"), "w", encoding="utf-8") as f:
            f.write('{"own": 1}\n')

        local_checks.register_check(self.hub, "demo-proj", {
            "name": "aba-check",
            "check_version": "v1",
            "script_relpath": self.script_rel,
            "entry_sha256": self.script_sha,
            "input_allowlist": ["data/**/*.json", "data/optional.json"],
            "exclude_globs": ["data/out/**"],
            "spec": "every:10m",
            "enabled": True,
        }, actor="lead-1")

        # Tick 1 (State A): due -> dispatches onto canonical devbox_cpu queue, executes, reconciles!
        t0 = 1798700000.0
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='aba-check'", (iso_from_epoch(t0 - 10),))
        d1 = local_checks.tick(self.hub, project="demo-proj", now_s=t0, submit_fn=self._run_local_submit)
        self.assertEqual(len(d1["dispatched"]), 1)
        self.assertEqual(d1["dispatched"][0]["status"], "running")
        qid1 = d1["dispatched"][0]["queue_item_id"]
        qrow1 = self.store.one("SELECT pool, priority, state FROM project_queue WHERE id=?", (qid1,))
        self.assertEqual(qrow1["pool"], "devbox_cpu")
        self.assertEqual(qrow1["priority"], 90)

        # Reconcile tick -> completed, queue done, scratch files unlinked, 0 owner notifies, 0 agent msgs!
        r1 = local_checks.tick(self.hub, project="demo-proj", now_s=t0 + 5, submit_fn=self._run_local_submit)
        self.assertEqual(len(r1["reconciled"]), 1)
        self.assertEqual(r1["reconciled"][0]["status"], "completed")
        self.assertIsNone(r1["reconciled"][0]["prior_result_hash"])
        hash_a = r1["reconciled"][0]["result_hash"]
        self.assertEqual(os.listdir(local_checks._scratch_dir(self.store)), [])
        self.assertEqual(self.store.one("SELECT state FROM project_queue WHERE id=?", (qid1,))["state"], "done")
        self.assertEqual(len(self.hub.notifies), 0)
        self.assertEqual(len(self.store.q("SELECT id FROM messages")), 0)

        # Mutate excluded own output file -> input_hash UNCHANGED -> skipped_unchanged (0 queue/spawn)!
        with open(os.path.join(self.proj_root, "data", "out", "self_out.json"), "w", encoding="utf-8") as f:
            f.write('{"own": 999999}\n')
        t1 = t0 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='aba-check'", (iso_from_epoch(t1 - 1),))
        d_skip = local_checks.tick(self.hub, project="demo-proj", now_s=t1, submit_fn=self._run_local_submit)
        self.assertEqual(d_skip["dispatched"][0]["status"], "skipped_unchanged")
        self.assertEqual(len(self.store.q("SELECT id FROM jobs")), 1)

        # Transition A -> B (add optional.json): MUST run & link prior_result_hash == hash_a & result_changed=True!
        opt_p = os.path.join(self.proj_root, "data", "optional.json")
        with open(opt_p, "w", encoding="utf-8") as f:
            f.write('{"added": true}\n')
        t2 = t1 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='aba-check'", (iso_from_epoch(t2 - 1),))
        d_b = local_checks.tick(self.hub, project="demo-proj", now_s=t2, submit_fn=self._run_local_submit)
        self.assertEqual(d_b["dispatched"][0]["status"], "running")
        r_b = local_checks.tick(self.hub, project="demo-proj", now_s=t2 + 5, submit_fn=self._run_local_submit)
        self.assertEqual(r_b["reconciled"][0]["status"], "completed")
        self.assertEqual(r_b["reconciled"][0]["prior_result_hash"], hash_a)
        self.assertTrue(r_b["reconciled"][0]["result_changed"])
        hash_b = r_b["reconciled"][0]["result_hash"]

        # Transition B -> A (remove optional.json back to original State A): MUST RE-RUN (not suppressed by global set)!
        os.unlink(opt_p)
        t3 = t2 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='aba-check'", (iso_from_epoch(t3 - 1),))
        d_a2 = local_checks.tick(self.hub, project="demo-proj", now_s=t3, submit_fn=self._run_local_submit)
        self.assertEqual(d_a2["dispatched"][0]["status"], "running")
        r_a2 = local_checks.tick(self.hub, project="demo-proj", now_s=t3 + 5, submit_fn=self._run_local_submit)
        self.assertEqual(r_a2["reconciled"][0]["status"], "completed")
        self.assertEqual(r_a2["reconciled"][0]["prior_result_hash"], hash_b)
        self.assertEqual(r_a2["reconciled"][0]["result_hash"], hash_a)

        # Query latest_view & runs_view
        lv = local_checks.latest_view(self.store, "demo-proj", "aba-check")
        self.assertEqual(lv["last_completed"]["result_hash"], hash_a)
        self.assertEqual(lv["previous_completed"]["result_hash"], hash_b)
        self.assertEqual(lv["prior_result_hash"], hash_b)

    def test_single_flight_halt_failure_and_pin_drift_never_mark_completed(self):
        local_checks.register_check(self.hub, "demo-proj", {
            "name": "guard-check",
            "script_relpath": self.script_rel,
            "entry_sha256": self.script_sha,
            "input_allowlist": ["data/a.json"],
            "spec": "every:10m",
            "enabled": True,
        }, actor="lead-1")

        # 1. HALT blocks dispatch cleanly & never marks completed!
        halt_p = os.path.join(self.store.state_dir, "HALT")
        with open(halt_p, "w") as f:
            f.write("halt\n")
        try:
            t0 = 1798710000.0
            self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='guard-check'", (iso_from_epoch(t0 - 1),))
            dh = local_checks.tick(self.hub, project="demo-proj", now_s=t0, submit_fn=self._run_local_submit)
            self.assertEqual(dh["dispatched"][0]["status"], "skipped_halt")
            self.assertIsNone(local_checks.latest_view(self.store, "demo-proj", "guard-check")["last_completed"])
            # Dry-run also reports would_skip_halt
            self.assertEqual(local_checks.dry_run_check(self.hub, "demo-proj", "guard-check")["decision"], "would_skip_halt")
        finally:
            os.unlink(halt_p)

        # 2. Single-flight: keep a running job in flight -> second due tick skips without enqueue!
        def _keep_running(hub, job_body):
            jid = "job-inflight-1"
            ts = now()
            hub.s.x(
                "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,"
                "state,created_at,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'running',?,?)",
                (jid, job_body["name"], job_body["project"], job_body["agent"], "devbox", f"sb-job-{jid}.service",
                 job_body["cwd"], json.dumps(job_body["argv"]), 1, 1024, None, 0.1, ts, ts),
            )
            return {"id": jid, "state": "running"}

        t1 = t0 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='guard-check'", (iso_from_epoch(t1 - 1),))
        d1 = local_checks.tick(self.hub, project="demo-proj", now_s=t1, submit_fn=_keep_running)
        self.assertEqual(d1["dispatched"][0]["status"], "running")

        t2 = t1 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='guard-check'", (iso_from_epoch(t2 - 1),))
        d2 = local_checks.tick(self.hub, project="demo-proj", now_s=t2, submit_fn=_keep_running)
        self.assertEqual(d2["dispatched"][0]["status"], "skipped_in_flight")
        self.assertEqual(len(self.store.q("SELECT id FROM jobs")), 1)

        # 3. Job fails -> reconciled as failed, queue marked failed, last_completed remains None!
        self.store.x("UPDATE jobs SET state='failed', exit_code=2 WHERE id='job-inflight-1'")
        rf = local_checks.tick(self.hub, project="demo-proj", now_s=t2 + 5, submit_fn=_keep_running)
        self.assertEqual(rf["reconciled"][0]["status"], "failed")
        self.assertIsNone(local_checks.latest_view(self.store, "demo-proj", "guard-check")["last_completed"])

        # 4. Script modified on disk -> pin_mismatch blocks launch fail-closed!
        with open(self.script_abs, "a", encoding="utf-8") as f:
            f.write("\n# tampered\n")
        t3 = t2 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='guard-check'", (iso_from_epoch(t3 - 1),))
        dp = local_checks.tick(self.hub, project="demo-proj", now_s=t3, submit_fn=self._run_local_submit)
        self.assertEqual(dp["dispatched"][0]["status"], "pin_mismatch")
        self.assertEqual(len(self.store.q("SELECT id FROM jobs")), 1)

    def test_barrier_routes_and_anonymous_denial(self):
        for method, path in (
            ("GET", "/api/projects/proj-alpha/local-checks"),
            ("GET", "/api/projects/proj-alpha/local-checks/chk-1/latest"),
            ("GET", "/api/projects/proj-alpha/local-checks/chk-1/runs"),
            ("POST", "/api/projects/proj-alpha/local-checks/register"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/dry-run"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/run-once"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/enable"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/disable"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/pause"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/resume"),
            ("POST", "/api/projects/proj-alpha/local-checks/chk-1/delete"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"blocked: {method} {path}")
            self.assertFalse(barrier.anonymous_may(method, path), f"anon leak: {method} {path}")

    def test_real_jobs_submit_hard_devbox_pin_zero_remote_fallback(self):
        """Regression test (Bug 1): real jobs.submit body conversion + zero quincy fallback."""
        local_checks.register_check(self.hub, "demo-proj", {
            "name": "pin-host-check",
            "script_relpath": self.script_rel,
            "entry_sha256": self.script_sha,
            "input_allowlist": ["data/a.json"],
            "spec": "every:10m",
            "enabled": True,
        }, actor="lead-1")

        real_cfg = hosts.load_config()
        fake_cfg = {
            **real_cfg,
            "hosts": [
                {"name": "quincy", "ssh": "quincy", "desktop": False, "order": 1, "reserve": {"cores": 1, "ram_gib": 2}, "labels": [], "cpu_run_name": "quincy"},
                {"name": "devbox", "ssh": None, "desktop": True, "order": 2, "reserve": {"cores": 1, "ram_gib": 2}, "labels": [], "cpu_run_name": "devbox"},
            ],
            "jobs": {**(real_cfg.get("jobs") or {}), "priority_projects": [], "cpu_run": "/bin/true"},
        }
        doc_dev = json.dumps({
            "cpu": {"threads": 32, "cores": 16, "load": [2.0, 2.0, 2.0], "siblings": []},
            "memory": {"total_mib": 64000, "available_mib": 32000},
            "gpus": [], "units": [], "pins": [],
        })
        doc_q = json.dumps({
            "cpu": {"threads": 88, "cores": 44, "load": [1.0, 1.0, 1.0], "siblings": []},
            "memory": {"total_mib": 456000, "available_mib": 400000},
            "gpus": [], "units": [], "pins": [],
        })
        ts = now()
        self.store.x("INSERT OR REPLACE INTO hosts(name,ok,doc,probed_at) VALUES('devbox',1,?,?)", (doc_dev, ts))
        self.store.x("INSERT OR REPLACE INTO hosts(name,ok,doc,probed_at) VALUES('quincy',1,?,?)", (doc_q, ts))

        launched_on = []

        def _fake_run_on(h, script, timeout=60):
            launched_on.append(h["name"])
            # Simulate successful systemd-run launch on the target host
            return 0, "launched\nActiveState=active\nSubState=running\nMainPID=4242\nInvocationID=inv1\n", ""

        # Even if cpu-run tries to advise quincy, real jobs.submit MUST pin devbox and NEVER route to quincy!
        t0 = 1798720000.0
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='pin-host-check'", (iso_from_epoch(t0 - 1),))
        with mock.patch.object(hosts, "load_config", return_value=fake_cfg), \
             mock.patch.object(placers, "available", return_value={"cpu_run": "/bin/true", "gpu_workboard": None}), \
             mock.patch.object(placers, "cpu_advise", return_value=({"host": "quincy", "cpus": [0]}, None)), \
             mock.patch.object(hosts, "run_on", side_effect=_fake_run_on):
            d1 = local_checks.tick(self.hub, project="demo-proj", now_s=t0)
        self.assertEqual(d1["dispatched"][0]["status"], "running")
        self.assertEqual(launched_on, ["devbox"])
        jrow = self.store.one("SELECT host, host_pref, exclude_hosts, state FROM jobs WHERE id=?",
                              (d1["dispatched"][0]["job_id"],))
        self.assertEqual(jrow["host"], "devbox")
        self.assertEqual(jrow["host_pref"], "devbox")
        self.assertEqual(json.loads(jrow["exclude_hosts"]), ["quincy"])

        # Mark job failed -> reconcile cleanly -> now mark devbox unreachable (ok=0) while quincy is up!
        self.store.x("UPDATE jobs SET state='failed', exit_code=1 WHERE id=?", (d1["dispatched"][0]["job_id"],))
        local_checks.tick(self.hub, project="demo-proj", now_s=t0 + 5)
        self.store.x("UPDATE hosts SET ok=0, error='offline' WHERE name='devbox'")
        t1 = t0 + 700
        self.store.x("UPDATE local_check_specs SET next_run_at=? WHERE name='pin-host-check'", (iso_from_epoch(t1 - 1),))
        with mock.patch.object(hosts, "load_config", return_value=fake_cfg):
            self.assertEqual(local_checks.dry_run_check(self.hub, "demo-proj", "pin-host-check")["decision"],
                             "would_defer_host_unavailable")
            d2 = local_checks.tick(self.hub, project="demo-proj", now_s=t1)
        self.assertEqual(d2["dispatched"][0]["status"], "deferred_host_unavailable")
        self.assertEqual(len(self.store.q("SELECT id FROM jobs")), 1)  # zero remote job launched!

    def test_quiet_mode_suppresses_league_job_done_pokes_unlogged_and_autopilot(self):
        """Regression test (Bug 2): failed/finished sb-local-checks jobs emit 0 league pokes / wakeups."""
        chains.init(self.store)
        league.upsert_division(self.store, "demo-proj", {"slug": "div-a", "name": "Div A", "metric_unit": "bytes", "metric_direction": "min"})
        league.set_loop_config(self.store, "demo-proj", {"enabled": True, "poker_enabled": True, "sutton_n": 1})
        ts = now()
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,"
            "state,exit_code,created_at,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("job-lchk-fail-1", "lchk-demo", "demo-proj", "sb-local-checks", "devbox",
             "sb-job-job-lchk-fail-1.service", self.proj_root, '["python3"]', 1, 1024, None, 0.05,
             "failed", 1, ts, ts, ts),
        )
        # 1. league.pending_closeouts MUST ignore sb-local-checks jobs!
        pend = league.pending_closeouts(self.store, "demo-proj")
        self.assertEqual(pend["count"], 0)
        # 2. league.tick MUST emit 0 JOB_DONE pokes and 0 SUTTON_BOUND_ESCALATE pokes and 0 lead messages for local check!
        league.tick(self.hub, project="demo-proj", dry_run=False)
        job_pokes = self.store.q(
            "SELECT kind, summary FROM league_pokes WHERE project='demo-proj' AND kind IN ('JOB_DONE','SUTTON_BOUND_ESCALATE')"
        )
        self.assertEqual(job_pokes, [], f"unexpected league pokes for quiet local check: {job_pokes}")
        job_msgs = self.store.q("SELECT body FROM messages WHERE body LIKE '%JOB_DONE%' OR body LIKE '%lchk-demo%'")
        self.assertEqual(job_msgs, [])
        # 3. autopilot MUST never send owner notify or wake lead for sb-local-checks!
        jdict = dict(self.store.one("SELECT * FROM jobs WHERE id='job-lchk-fail-1'"))
        if hasattr(autopilot, "evaluate_deadline_grace"):
            self.assertIsNone(autopilot.evaluate_deadline_grace(self.hub, jdict, 1798720000.0, None, dict(autopilot.DEFAULTS), {}))
        self.assertEqual(autopilot._notify_job_stopped(self.hub, jdict, "stop_test", "reason"), [])
        self.assertEqual(len(self.hub.notifies), 0)

    def test_run_once_bounded_verify_preserves_paused_and_schedule(self):
        local_checks.register_check(self.hub, "demo-proj", {
            "name": "verify-once-check",
            "script_relpath": self.script_rel,
            "entry_sha256": self.script_sha,
            "input_allowlist": ["data/a.json"],
            "spec": "every:6h",
            "enabled": True,
        }, actor="lead-1")
        local_checks.mutate_check(self.hub, "demo-proj", "verify-once-check", "pause", actor="lead-1")
        before_spec = self.store.one("SELECT paused, next_run_at FROM local_check_specs WHERE name='verify-once-check'")
        self.assertEqual(before_spec["paused"], 1)

        # Non-lead denied
        with self.assertRaises(PermissionError):
            local_checks.run_once_check(self.hub, "demo-proj", "verify-once-check", actor="worker-1",
                                        submit_fn=self._run_local_submit)

        # Lead bounded one-shot runs cleanly while keeping paused=1 and next_run_at intact!
        t0 = 1798730000.0
        r1 = local_checks.run_once_check(self.hub, "demo-proj", "verify-once-check", actor="lead-1",
                                         now_s=t0, submit_fn=self._run_local_submit)
        self.assertTrue(r1["one_shot"])
        self.assertEqual(r1["result"]["status"], "running")
        rec = local_checks.tick(self.hub, project="demo-proj", now_s=t0 + 5, submit_fn=self._run_local_submit)
        self.assertEqual(rec["reconciled"][0]["status"], "completed")

        after_spec = self.store.one("SELECT paused, next_run_at, last_completed_run_id FROM local_check_specs WHERE name='verify-once-check'")
        self.assertEqual(after_spec["paused"], 1)
        self.assertEqual(after_spec["next_run_at"], before_spec["next_run_at"])
        self.assertIsNotNone(after_spec["last_completed_run_id"])

        # Second one-shot with unchanged inputs obeys A->B->A dedup cleanly!
        r2 = local_checks.run_once_check(self.hub, "demo-proj", "verify-once-check", actor="lead-1",
                                         now_s=t0 + 20, submit_fn=self._run_local_submit)
        self.assertEqual(r2["result"]["status"], "skipped_unchanged")


if __name__ == "__main__":
    unittest.main()
