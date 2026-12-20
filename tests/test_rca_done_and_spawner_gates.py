"""RCA regression & negative-falsification tests for:
1. switchboard/spawner.py semantic JSON failure detection (exit_code=0 vs LOGIC_BREAK/FAILED/...) + headless sb guard.
2. switchboard/queues.py compute done gate + retry->done bypass lock + manual-reconcile attest/artifact verification.
"""
import hashlib
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from switchboard import claims, queues, quota, spawner
from switchboard.store import Store, iso_from_epoch, now


class _FakeHub:
    def __init__(self, store):
        self.s = store

    def context_scope(self, actor, project):
        return project or "alpha"


class TestSpawnerSemanticAndHeadlessGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sbsp-rca-")
        self.addCleanup(self.tmp.cleanup)
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name
        self.addCleanup(self._restore_env)
        self.s = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.s.db.close)
        self.hub = _FakeHub(self.s)
        self.gov = quota.QuotaGovernor()
        self.accts = [{"name": "oai", "kind": "codex", "config_dir": self.tmp.name}]
        self.usage = {
            "oai": {
                "read_at": now(), "stale": False, "error": None,
                "limits": [{"key": "session", "used": 10}, {"key": "weekly", "used": 10}],
            },
        }

    def _restore_env(self):
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state

    def test_semantic_json_failures_override_exit_code_zero(self):
        # Exact Exp 7 markdown-fenced LOGIC_BREAK JSON shape
        fenced = (
            "```json\n"
            + json.dumps({
                "task_id": "exp7_prereg01_eenah",
                "queue_id": 7263,
                "status": "LOGIC_BREAK",
                "n_vault_files": 0,
                "n_predictions_executed": 0,
                "sb_jobs": [],
                "hard_logic_break": "SB_IDENTITY_REFUSED: You are not an agent on the Switchboard",
            }, indent=2)
            + "\n```\n"
        )
        out_p = os.path.join(self.tmp.name, "exp7_prereg01_eenah.json")
        rec = spawner.run_ephemeral_task(
            self.hub,
            {"id": "exp7_prereg01_eenah", "prompt": "run analysis", "out": out_p},
            governor=self.gov,
            runner_fn=lambda *a, **kw: (0, fenced, ""),
            default_providers=("codex",),
            usage_override=self.usage,
            accounts_override=self.accts,
        )
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["status"], "logic_break")
        self.assertEqual(rec["semantic_status"], "LOGIC_BREAK")
        self.assertEqual(rec["exit_code"], 0)
        self.assertIn("SB_IDENTITY_REFUSED", rec["error"])
        self.assertTrue(os.path.isfile(out_p))
        with open(spawner.receipt_path_for(out_p), "r", encoding="utf-8") as f:
            disk_rec = json.load(f)
        self.assertFalse(disk_rec["ok"])
        self.assertEqual(disk_rec["status"], "logic_break")
        # valid_checkpoint MUST return None for semantic-failure output
        self.assertIsNone(spawner.valid_checkpoint(out_p))

        # Even if a legacy receipt falsely stamped ok=True with matching sha256, valid_checkpoint MUST reject it!
        corrupt_rec = dict(disk_rec, ok=True, status="done", error=None)
        with open(spawner.receipt_path_for(out_p), "w", encoding="utf-8") as f:
            json.dump(corrupt_rec, f)
        self.assertIsNone(spawner.valid_checkpoint(out_p))

        # Every required semantic failure status + ok=False + non-empty hard_logic_break fails closed
        for st in ("LOGIC_BREAK", "FAILED", "ERROR", "BLOCKED", "REFUSED", "AUTH_BLOCK", "PARTIAL"):
            sem = spawner.inspect_semantic_output(json.dumps({"status": st, "reason": f"hit {st}"}))
            self.assertFalse(sem["ok"], f"{st} must fail closed")
            self.assertEqual(sem["status"], st.lower())
        sem_ok_false = spawner.inspect_semantic_output(json.dumps({"ok": False, "error": "nope"}))
        self.assertFalse(sem_ok_false["ok"])
        self.assertEqual(sem_ok_false["status"], "failed")
        sem_hlb = spawner.inspect_semantic_output(json.dumps({"status": "DONE", "hard_logic_break": "broken invariant"}))
        self.assertFalse(sem_hlb["ok"])
        self.assertEqual(sem_hlb["status"], "logic_break")

        # Valid JSON and plain text pass cleanly
        self.assertTrue(spawner.inspect_semantic_output(json.dumps({"status": "OK", "ok": True, "hard_logic_break": None}))["ok"])
        self.assertTrue(spawner.inspect_semantic_output("All checks passed cleanly.")["ok"])

    def test_sweep_marks_completed_with_errors_on_semantic_logic_break(self):
        mgr = spawner.SweepManager(governor=self.gov)
        out_p = os.path.join(self.tmp.name, "t1.json")
        sw = mgr.start(
            self.hub,
            {
                "project": "alpha",
                "providers": ["codex"],
                "tasks": [{"id": "t1", "prompt": "audit data", "out": out_p}],
            },
            actor="alpha-lead",
            runner_fn=lambda *a, **kw: (0, '```json\n{"status":"LOGIC_BREAK","hard_logic_break":"zero executed"}\n```', ""),
            usage_override=self.usage,
            accounts_override=self.accts,
        )
        sid = sw["id"]
        deadline = time.time() + 10
        cur = mgr.get(sid)
        while cur["state"] == "running" and time.time() < deadline:
            time.sleep(0.05)
            cur = mgr.get(sid)
        self.assertEqual(cur["state"], "completed_with_errors")
        self.assertEqual(cur["counts"].get("done", 0), 0)
        self.assertEqual(cur["counts"].get("logic_break", 0), 1)
        self.assertEqual(cur["tasks"][0]["status"], "logic_break")

    def test_headless_sb_identity_guard_refuses_by_default_and_warns_with_opt_in(self):
        mgr = spawner.SweepManager(governor=self.gov)
        out_p = os.path.join(self.tmp.name, "bad_sb.json")
        # Asking headless worker to call sb queue / sb run fails closed before wasting quota
        with self.assertRaises(ValueError) as ctx:
            mgr.start(
                self.hub,
                {
                    "project": "alpha",
                    "providers": ["codex"],
                    "tasks": [{"id": "t1", "prompt": "Claim work via sb queue claim and launch sb run -- python train.py", "out": out_p}],
                },
                actor="alpha-lead",
                runner_fn=lambda *a, **kw: (0, "{}", ""),
                usage_override=self.usage,
                accounts_override=self.accts,
            )
        self.assertIn("SB_IDENTITY_REFUSED", str(ctx.exception))

        # Ephemeral sb spawn --out also guards
        with self.assertRaises(ValueError):
            spawner.spawn_agent(
                self.hub,
                {"project": "alpha", "provider": "codex", "out": out_p, "task": "Run sb queue done 7263"},
                actor="alpha-lead",
                governor=self.gov,
                runner_fn=lambda *a, **kw: (0, "{}", ""),
                usage_override=self.usage,
                accounts_override=self.accts,
            )

        # Negated instruction ("do not run sb queue") is NOT blocked
        self.assertEqual(spawner.detect_headless_sb_mismatch("Do not run sb queue or never call sb run here."), [])

        # Opt-in allow_headless_sb_commands=True proceeds and returns explicit warning
        res = spawner.spawn_agent(
            self.hub,
            {
                "project": "alpha", "provider": "codex", "out": out_p,
                "task": "Review documentation mentioning sb run and sb queue",
                "allow_headless_sb_commands": True,
            },
            actor="alpha-lead",
            governor=self.gov,
            runner_fn=lambda *a, **kw: (0, '{"status":"OK"}', ""),
            usage_override=self.usage,
            accounts_override=self.accts,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("warnings"))

    def test_logic_break_receipt_file_rejected_as_invalid_checkpoint(self):
        bad_out = os.path.join(self.tmp.name, "logic_break_receipt.json")
        with open(bad_out, "w", encoding="utf-8") as f:
            json.dump({"status": "LOGIC_BREAK", "reason": "missing required identity"}, f)
        with open(bad_out, "r", encoding="utf-8") as f:
            txt = f.read()
        sem = spawner.inspect_semantic_output(txt)
        self.assertFalse(sem["ok"])
        self.assertEqual(sem["status"], "logic_break")
        self.assertIsNone(spawner.valid_checkpoint(bad_out))

class TestQueueDoneGateAndRetryBypass(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sbq-rca-")
        self.addCleanup(self.tmp.cleanup)
        self.old_state = os.environ.get("SB_STATE")
        self.old_g4 = queues.G4_QUEUE_DB
        os.environ["SB_STATE"] = self.tmp.name
        queues.G4_QUEUE_DB = None
        self.addCleanup(self._restore_env)
        self.s = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.s.db.close)
        queues.init(self.s)
        self.s.db.executescript(claims.ATTESTS)
        self.hub = SimpleNamespace(s=self.s)
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-1234abcd", "alpha-lead", "alpha", now(), "verified blind vault", 1, 2, 0, "[]"),
        )
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-fail0001", "alpha-lead", "alpha", now(), "failed attest", 0, 1, 1, "[]"),
        )
        self.s.x(
            "INSERT INTO attests(id, agent, project, at, claim, ok, checks, failed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-othr0002", "other", "beta", now(), "other proj", 1, 1, 0, "[]"),
        )

    def _restore_env(self):
        queues.G4_QUEUE_DB = self.old_g4
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state

    def test_compute_done_refused_from_queued_without_passing_job_or_manual_reconcile(self):
        for kind in ("eval", "train", "bench", "benchmark", "build"):
            it = queues.enqueue(
                self.s, "alpha",
                {"title": f"task {kind}", "kind": kind, "pool": "cpu-pool", "priority": 20},
                actor="alpha-lead",
            )
            with self.assertRaises(PermissionError, msg=f"{kind} queued->done must be refused"):
                queues.transition(self.s, "alpha", it["id"], "done", {"summary": "reconciled"}, actor="alpha-lead")

        # Claimed without a linked passing job also refused
        it2 = queues.enqueue(
            self.s, "alpha",
            {"title": "task claimed eval", "kind": "eval", "pool": "cpu-pool"},
            actor="alpha-lead",
        )
        queues.claim(self.s, "alpha", actor="mgr", pool="cpu-pool", item_id=it2["id"])
        with self.assertRaises(PermissionError):
            queues.transition(self.s, "alpha", it2["id"], "done", {"summary": "no job"}, actor="mgr")

        # Linked job that failed or exited non-zero refused
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-bad-1", "bad-eval", "alpha", "mgr", "failed", 1, now(), now()),
        )
        queues.transition(self.s, "alpha", it2["id"], "start", {"job_id": "job-bad-1"}, actor="mgr")
        with self.assertRaises(PermissionError):
            queues.transition(self.s, "alpha", it2["id"], "done", {"summary": "bad job"}, actor="mgr")

        # Linked job finished with exit_code=0 succeeds!
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-good-1", "good-eval", "alpha", "mgr", "finished", 0, now(), now()),
        )
        done_it = queues.transition(
            self.s, "alpha", it2["id"], "done",
            {"job_id": "job-good-1", "summary": "verified exit 0"},
            actor="mgr",
        )
        self.assertEqual(done_it["state"], "done")
        self.assertEqual(done_it["job_id"], "job-good-1")

    def test_retry_to_done_bypass_blocked_including_stale_pre_retry_job(self):
        # Reproduces exact #7267/#7270 failure: failed -> retry -> queued -> done (0 new runs)
        for kind in ("eval", "command"):
            it = queues.enqueue(
                self.s, "alpha",
                {"title": f"timed out {kind}", "kind": kind, "pool": "cpu-pool"},
                actor="alpha-lead",
            )
            queues.claim(self.s, "alpha", actor="mgr", pool="cpu-pool", item_id=it["id"])
            queues.transition(self.s, "alpha", it["id"], "fail", {"error": "timeout"}, actor="mgr")
            queues.transition(self.s, "alpha", it["id"], "retry", {"note": "retry"}, actor="alpha-lead")
            # Immediate retry -> done MUST fail closed!
            with self.assertRaises(PermissionError, msg=f"{kind} retry->done must fail"):
                queues.transition(self.s, "alpha", it["id"], "done", {"summary": "false reconcile"}, actor="alpha-lead")

        # Stale job finished BEFORE retry cannot be passed to close a retried item
        it3 = queues.enqueue(self.s, "alpha", {"title": "retried eval", "kind": "eval", "pool": "cpu-pool"}, actor="a")
        old_fin = iso_from_epoch(time.time() - 120)
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-old-pre-retry", "old", "alpha", "a", "finished", 0, old_fin, old_fin),
        )
        queues.claim(self.s, "alpha", actor="mgr", pool="cpu-pool", item_id=it3["id"])
        queues.transition(self.s, "alpha", it3["id"], "fail", {"error": "timeout"}, actor="mgr")
        queues.transition(self.s, "alpha", it3["id"], "retry", {"note": "rerun"}, actor="mgr")
        with self.assertRaises(PermissionError):
            queues.transition(self.s, "alpha", it3["id"], "done", {"job_id": "job-old-pre-retry"}, actor="mgr")

    def test_force_manual_reconcile_requires_valid_attest_and_verified_non_logic_break_result(self):
        it = queues.enqueue(
            self.s, "alpha",
            {"title": "task manual reconcile test", "kind": "eval", "pool": "cpu-pool"},
            actor="alpha-lead",
        )
        good_file = os.path.join(self.tmp.name, "vault_report.json")
        with open(good_file, "w", encoding="utf-8") as f:
            json.dump({"status": "OK", "n_predictions_executed": 8}, f)
        bad_file = os.path.join(self.tmp.name, "logic_break.json")
        with open(bad_file, "w", encoding="utf-8") as f:
            json.dump({"status": "LOGIC_BREAK", "hard_logic_break": "zero executed"}, f)
        empty_file = os.path.join(self.tmp.name, "empty.txt")
        open(empty_file, "w", encoding="utf-8").close()

        # Missing attest -> refused
        with self.assertRaises(PermissionError):
            queues.transition(
                self.s, "alpha", it["id"], "done",
                {"force_manual_reconcile": True, "result_path": good_file},
                actor="alpha-lead",
            )
        # Failed / wrong-project / nonexistent attest -> refused
        for bad_att in ("att-deadbeef", "att-fail0001", "att-othr0002"):
            with self.assertRaises(PermissionError):
                queues.transition(
                    self.s, "alpha", it["id"], "done",
                    {"force_manual_reconcile": True, "attest": bad_att, "result_path": good_file},
                    actor="alpha-lead",
                )
        # Missing / empty / LOGIC_BREAK result file -> refused
        for bad_res in ("", os.path.join(self.tmp.name, "missing.json"), empty_file, bad_file):
            with self.assertRaises(PermissionError):
                queues.transition(
                    self.s, "alpha", it["id"], "done",
                    {"force_manual_reconcile": True, "attest": "att-1234abcd", "result_path": bad_res},
                    actor="alpha-lead",
                )

        # Valid attest + real existing non-empty valid artifact -> SUCCEEDS!
        done_it = queues.transition(
            self.s, "alpha", it["id"], "done",
            {"force_manual_reconcile": True, "attest": "att-1234abcd", "result_path": good_file, "summary": "verified"},
            actor="alpha-lead",
        )
        self.assertEqual(done_it["state"], "done")
        self.assertEqual(done_it["result_path"], good_file)
        shown = queues.show(self.s, "alpha", it["id"])
        self.assertTrue(any("manual-reconcile att-1234abcd" in (e.get("detail") or "") for e in shown["events"]))

        # Manual pool is exempt from compute gate
        man = queues.enqueue(self.s, "alpha", {"title": "manual review", "kind": "eval", "pool": "manual"}, actor="a")
        self.assertEqual(queues.transition(self.s, "alpha", man["id"], "done", {"summary": "reviewed"}, actor="a")["state"], "done")

    def test_tick_fails_finished_job_with_nonzero_exit_code(self):
        it = queues.enqueue(self.s, "alpha", {"title": "eval tick", "kind": "eval", "pool": "cpu-pool"}, actor="a")
        queues.claim(self.s, "alpha", actor="mgr", pool="cpu-pool", item_id=it["id"])
        self.s.x(
            "INSERT INTO jobs(id,name,project,agent,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
            ("job-nonzero", "bad-fin", "alpha", "mgr", "finished", 2, now(), now()),
        )
        queues.transition(self.s, "alpha", it["id"], "start", {"job_id": "job-nonzero"}, actor="mgr")
        queues.tick(self.hub)
        self.assertEqual(queues.show(self.s, "alpha", it["id"])["state"], "failed")


if __name__ == "__main__":
    unittest.main()
