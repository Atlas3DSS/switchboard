"""Unit tests for switchboard/spawner.py (sb spawn, sb sweep) and switchboard/collapse.py (scale-to-zero)."""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from switchboard import barrier, collapse, quota, spawner
from switchboard.store import Store, iso_from_epoch, now


class SpawnerAndCollapseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,lead,updated_at) VALUES(?,?,0,0,?,?)",
            ("alpha", "Alpha", "alpha-lead", now()),
        )
        self.gov = quota.QuotaGovernor()
        self.blind_set = set()
        self.created = []

        def fake_create(b):
            aid = f"sp-{len(self.created) + 1}"
            self.store.x(
                "INSERT INTO agents(id,project,title,provider,account,model,mode,paused,gone,state,created_at) "
                "VALUES(?,?,?,?,?,?,?,0,0,'idle',?)",
                (aid, b["project"], b.get("title") or aid, b["provider"], b["account"], b.get("model"), "terminal", now()),
            )
            self.created.append(b)
            return {"id": aid, "project": b["project"], "provider": b["provider"], "account": b["account"], "model": b.get("model")}

        self.hub = SimpleNamespace(
            s=self.store,
            t=SimpleNamespace(
                status=lambda a: {"state": a.get("state") or "idle"},
                running=lambda aid: False,
                term=lambda aid: None,
                exit_cli=lambda aid, interrupt=False: True,
            ),
            context_scope=lambda viewer, pid=None, read=False: pid or "alpha",
            create_agent=fake_create,
            set_blind=lambda aid, on: (self.blind_set.add(aid) if on else self.blind_set.discard(aid)),
            agent_view=lambda a: {**a, "blind": a["id"] in self.blind_set},
            lead_of=lambda pid: (self.store.project(pid) or {}).get("lead"),
        )
        self.now_s = 1_765_500_000.0
        self.accts = [
            {"name": "agy-best", "kind": "antigravity", "config_dir": "/tmp/agy-best"},
            {"name": "agy-mid", "kind": "antigravity", "config_dir": "/tmp/agy-mid"},
            {"name": "oai", "kind": "codex", "config_dir": "/tmp/oai"},
        ]
        r5 = iso_from_epoch(self.now_s + 3600)
        rw = iso_from_epoch(self.now_s + 86400)
        self.use = {
            "agy-best": {"limits": [{"key": "session", "used": 1, "resets": r5}, {"key": "weekly", "used": 10, "resets": rw}]},
            "agy-mid": {"limits": [{"key": "session", "used": 0, "resets": r5}, {"key": "weekly", "used": 65, "resets": rw}]},
            "oai": {"limits": [{"key": "weekly", "used": 30, "resets": rw}]},
        }

    def tearDown(self):
        self.store.db.close()
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def test_spawn_agent_picks_highest_bottleneck_and_arms_blind_curtain(self):
        res = spawner.spawn_agent(
            self.hub,
            {"project": "alpha", "title": "blind-world-1", "providers": "antigravity,codex", "blind": True},
            governor=self.gov, usage_override=self.use, accounts_override=self.accts,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["chosen_account"], "agy-best")  # 90% bottleneck beats 70% oai & 35% agy-mid
        self.assertEqual(res["chosen_provider"], "antigravity")
        self.assertTrue(res["blind"])
        self.assertIn(res["agent"]["id"], self.blind_set)
        # Transient spawn lease auto-released
        self.assertEqual(self.gov.active_leases(), [])

    def test_sweep_enforces_caps_spills_429_writes_receipts_and_resumes_checkpoints(self):
        mgr = spawner.SweepManager(governor=self.gov)
        out_dir = os.path.join(self.tmp.name, "sweep-out")
        os.makedirs(out_dir, exist_ok=True)
        tasks = [{"id": f"w{i:02d}", "prompt": f"evaluate world {i}", "out": os.path.join(out_dir, f"w{i:02d}.txt")}
                 for i in range(1, 13)]

        lock = threading.Lock()
        in_flight = {}
        peak_per_acct = {}
        calls = []
        fail_once = {"hit": False}

        def fake_runner(prov, acct, prompt, **kw):
            with lock:
                in_flight[acct] = in_flight.get(acct, 0) + 1
                peak_per_acct[acct] = max(peak_per_acct.get(acct, 0), in_flight[acct])
                calls.append((prov, acct, prompt))
                trigger_429 = (acct == "agy-best" and not fail_once["hit"])
                if trigger_429:
                    fail_once["hit"] = True
            try:
                time.sleep(0.03)
                if trigger_429:
                    return 1, "", "HTTP 429 RESOURCE_EXHAUSTED"
                return 0, f"result for {prompt} on {acct}\n", ""
            finally:
                with lock:
                    in_flight[acct] -= 1

        sw = mgr.start(
            self.hub,
            {"project": "alpha", "tasks": tasks, "providers": "antigravity,codex",
             "max_per_account": 2, "max_concurrency": 6, "retries": 4},
            runner_fn=fake_runner, usage_override=self.use, accounts_override=self.accts,
        )
        deadline = time.time() + 10
        while sw["state"] == "running" and time.time() < deadline:
            time.sleep(0.05)
            sw = mgr.get(sw["id"])

        self.assertEqual(sw["state"], "done")
        self.assertEqual(sw["counts"]["done"], 12)
        self.assertEqual(sw["counts"]["failed"], 0)
        # Per-account concurrency cap respected strictly (<= 2)
        for acct, pk in peak_per_acct.items():
            self.assertLessEqual(pk, 2, f"{acct} exceeded cap: {pk}")
        # Spilled cleanly onto sibling accounts after 429 on agy-best
        self.assertGreaterEqual(len(sw["by_account"]), 2)
        # Every output file + receipt JSON exists with matching sha256
        for t in tasks:
            raw = open(t["out"], "rb").read()
            rec = json.loads(open(spawner.receipt_path_for(t["out"])).read())
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["out_sha256"], hashlib.sha256(raw).hexdigest())
        # All leases released cleanly
        self.assertEqual(self.gov.active_leases(), [])

        # Resume same manifest -> all 12 tasks skipped_checkpoint with ZERO runner calls!
        prev_calls = len(calls)
        sw2 = mgr.start(
            self.hub,
            {"project": "alpha", "tasks": tasks, "providers": "antigravity,codex", "max_per_account": 2},
            runner_fn=fake_runner, usage_override=self.use, accounts_override=self.accts,
        )
        deadline = time.time() + 5
        while sw2["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
            sw2 = mgr.get(sw2["id"])
        self.assertEqual(sw2["state"], "done")
        self.assertEqual(sw2["counts"]["skipped_checkpoint"], 12)
        self.assertEqual(len(calls), prev_calls)

    def test_idle_collapse_scale_to_zero_and_wake_on_highest_headroom(self):
        # Default enabled=False -> tick collapses nothing
        self.assertFalse(collapse.config(self.store)["enabled"])
        old_ts = iso_from_epoch(self.now_s - 7200)
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,paused,gone,state,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-lead", "alpha", "Lead", "antigravity", "agy-mid", "gemini-4-neon-high", "terminal", "sid-lead", old_ts, old_ts),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,paused,gone,state,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-w1", "alpha", "Worker", "antigravity", "agy-mid", "gemini-4-neon-high", "terminal", "sid-w1", old_ts, old_ts),
        )
        self.assertEqual(collapse.tick(self.hub, now_s=self.now_s), [])

        # While a running sb job exists on alpha: worker collapses, lead stays alive!
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,created_at) VALUES(?,?,?,?,?,?)",
            ("job-live-1", "run", "alpha", "alpha-w1", "running", old_ts),
        )
        c1 = collapse.candidates(self.hub, project="alpha", now_s=self.now_s)
        self.assertEqual([c["id"] for c in c1], ["alpha-w1"])

        # Once job finishes and project is truly idle -> BOTH worker AND lead collapse (scale to zero)!
        self.store.x("UPDATE jobs SET state='finished' WHERE id='job-live-1'")
        collapse.set_config(self.store, {"enabled": True})
        collapsed = collapse.tick(self.hub, now_s=self.now_s)
        self.assertEqual({c["id"] for c in collapsed}, {"alpha-lead", "alpha-w1"})
        self.assertEqual(self.store.agent("alpha-lead")["gone"], 1)
        self.assertIn("alpha-lead", collapse.archived(self.store))

        # Wake project lead -> revives on highest-headroom account (agy-best, 90% left) instead of old agy-mid (35% left)
        w = collapse.wake_project_lead(
            self.hub, "alpha", providers="antigravity,codex", governor=self.gov,
            usage_override=self.use, accounts_override=self.accts,
        )
        self.assertTrue(w["ok"])
        self.assertEqual(w["agent"]["id"], "alpha-lead")
        self.assertEqual(w["chosen_account"], "agy-best")
        self.assertEqual(self.store.agent("alpha-lead")["gone"], 0)
        self.assertEqual(self.store.agent("alpha-lead")["account"], "agy-best")

        # Barrier checks: spawn/sweeps/wake open to agents, fleet-wide POST /api/collapse owner-only
        self.assertTrue(barrier.agent_may("POST", "/api/spawn", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/sweeps", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/sweeps/sweep-1", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/sweeps/sweep-1/cancel", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/collapse", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/collapse/stale", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/collapse/wake", project="alpha"))
        self.assertFalse(barrier.agent_may("POST", "/api/collapse", project="alpha"))
        self.assertFalse(barrier.agent_may("POST", "/api/collapse/stale", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/collapse", project="switchboard"))
        self.assertTrue(barrier.agent_may("POST", "/api/collapse/stale", project="switchboard"))

    def test_stale_queue_auto_collapse_preserves_running_and_history(self):
        from switchboard import queues
        queues.init(self.store)
        old_ts = iso_from_epoch(self.now_s - 10 * 86400)
        fresh_ts = iso_from_epoch(self.now_s - 2 * 86400)
        future_rev = iso_from_epoch(self.now_s + 5 * 86400)

        # Work items: 1 stale todo (should drop), 1 fresh todo (keep), 1 stale with future review_after (keep)
        self.store.x(
            "INSERT INTO work(project,title,detail,status,priority,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("alpha", "stale rot item", "", "todo", 2, old_ts, old_ts),
        )
        self.store.x(
            "INSERT INTO work(project,title,detail,status,priority,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("alpha", "fresh live item", "", "todo", 1, fresh_ts, fresh_ts),
        )
        self.store.x(
            "INSERT INTO work(project,title,detail,status,priority,created_at,updated_at,review_after) VALUES(?,?,?,?,?,?,?,?)",
            ("alpha", "deferred item", "", "todo", 2, old_ts, old_ts, future_rev),
        )

        # Queue items: 1 stale paused (should cancel), 1 stale running (MUST keep), 1 stale queued linked to live job (MUST keep)
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,state,created_at) VALUES(?,?,?,?,?,?)",
            ("job-live-q", "run", "alpha", "alpha-lead", "running", old_ts),
        )
        self.store.x(
            "INSERT INTO project_queue(project,title,state,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("alpha", "stale paused rot", "paused", old_ts, old_ts),
        )
        self.store.x(
            "INSERT INTO project_queue(project,title,state,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("alpha", "active running job", "running", old_ts, old_ts),
        )
        self.store.x(
            "INSERT INTO project_queue(project,title,state,job_id,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("alpha", "linked to running job", "claimed", "job-live-q", old_ts, old_ts),
        )

        # Dry run changes nothing
        dry = collapse.collapse_stale_queues(self.hub, days=7, dry_run=True, now_s=self.now_s)
        self.assertEqual(len(dry["dropped_work"]), 1)
        self.assertEqual(len(dry["cancelled_queue"]), 1)
        self.assertEqual(dry["before"]["work"], 3)
        self.assertEqual(dry["after"]["work"], 3)

        # Live stale collapse (even while idle_collapse.enabled == False)
        self.assertFalse(collapse.config(self.store)["enabled"])
        self.assertTrue(collapse.stale_config(self.store)["enabled"])
        res = collapse.stale_tick(self.hub, now_s=self.now_s, force=True)
        self.assertEqual([w["title"] for w in res["dropped_work"]], ["stale rot item"])
        self.assertEqual([q["title"] for q in res["cancelled_queue"]], ["stale paused rot"])
        self.assertEqual(res["before"]["work"], 3)
        self.assertEqual(res["after"]["work"], 2)
        self.assertEqual(res["before"]["queue"], 3)
        self.assertEqual(res["after"]["queue"], 2)
        self.assertEqual(res["after"]["queue_running"], 1)

        # 100% preserved in SQLite history (status=dropped / state=cancelled, NOT deleted)
        w_row = self.store.one("SELECT status, detail FROM work WHERE title='stale rot item'")
        self.assertEqual(w_row["status"], "dropped")
        self.assertIn("preserved in --all history", w_row["detail"])
        q_row = self.store.one("SELECT state, last_error FROM project_queue WHERE title='stale paused rot'")
        self.assertEqual(q_row["state"], "cancelled")
        self.assertIn("preserved in --all history", q_row["last_error"])
        # Running & job-linked queue items untouched
        self.assertEqual(self.store.one("SELECT state FROM project_queue WHERE title='active running job'")["state"], "running")
        self.assertEqual(self.store.one("SELECT state FROM project_queue WHERE title='linked to running job'")["state"], "claimed")

    def test_real_binary_resolution_and_exec_cli_task_all_providers(self):
        # Real installed binary resolution (or clear FileNotFoundError for missing bin)
        fake_bin = os.path.join(self.tmp.name, "fake-cli.sh")
        with open(fake_bin, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "out_file=''\n"
                "args=\"$*\"\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = '-o' ]; then out_file=\"$2\"; shift 2; continue; fi\n"
                "  shift\n"
                "done\n"
                "if [ -n \"$out_file\" ]; then\n"
                "  stdin_txt=$(cat)\n"
                "  printf 'CODEX_OUT:%s|ARGS:%s\\n' \"$stdin_txt\" \"$args\" > \"$out_file\"\n"
                "  echo 'codex-stdout-ignored'\n"
                "elif [[ \"$args\" == *'--print'* ]]; then\n"
                "  printf 'AGY_ARGS:%s\\n' \"$args\"\n"
                "else\n"
                "  stdin_txt=$(cat)\n"
                "  printf 'CLAUDE_IN:%s|ARGS:%s\\n' \"$stdin_txt\" \"$args\"\n"
                "fi\n"
            )
        os.chmod(fake_bin, 0o755)

        saved_env = {k: os.environ.get(k) for k in ("SB_CLAUDE_BIN", "SB_CODEX_BIN", "SB_ANTIGRAVITY_BIN")}
        try:
            # Missing binary raises FileNotFoundError cleanly
            os.environ["SB_CLAUDE_BIN"] = "definitely-nonexistent-binary-xyz"
            with self.assertRaises(FileNotFoundError):
                spawner.resolve_cli_bin("claude")

            # Point all 3 provider env overrides at our real executable script
            os.environ["SB_CLAUDE_BIN"] = fake_bin
            os.environ["SB_CODEX_BIN"] = fake_bin
            os.environ["SB_ANTIGRAVITY_BIN"] = fake_bin

            self.assertEqual(spawner.resolve_cli_bin("claude"), fake_bin)
            self.assertEqual(spawner.resolve_cli_bin("codex"), fake_bin)
            self.assertEqual(spawner.resolve_cli_bin("antigravity"), fake_bin)

            # Exercise real _exec_cli_task for claude (stdin prompt, -p, --model sonnet)
            rc, out, err = spawner._exec_cli_task("claude", "atlas", "--leading-dash prompt", cwd=self.tmp.name, model="sonnet", timeout_s=30)
            self.assertEqual(rc, 0, err)
            self.assertIn("CLAUDE_IN:--leading-dash prompt", out)
            self.assertIn("--model sonnet", out)

            # Exercise real _exec_cli_task for codex (stdin prompt via '-', reads -o output file)
            rc, out, err = spawner._exec_cli_task("codex", "oai", "codex stdin prompt", cwd=self.tmp.name, model="gpt-6.2-astra", timeout_s=30)
            self.assertEqual(rc, 0, err)
            self.assertIn("CODEX_OUT:codex stdin prompt", out)
            self.assertIn("check_for_update_on_startup=false", out)

            # Exercise real _exec_cli_task for antigravity (--print <prompt>, --output-format text)
            rc, out, err = spawner._exec_cli_task("antigravity", "antigravity", "agy prompt text", cwd=self.tmp.name, model=None, timeout_s=30)
            self.assertEqual(rc, 0, err)
            self.assertIn("AGY_ARGS:", out)
            self.assertIn("--print agy prompt text", out)
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_ephemeral_spawn_respects_exclude_and_quarantines_auth_expired(self):
        out_p = os.path.join(self.tmp.name, "excl-out.txt")
        seen = []

        def fake_runner(prov, acct, prompt, **kw):
            seen.append(acct)
            if acct == "agy-mid":
                return 1, "", "Failed to authenticate: this login reached its time limit"
            return 0, f"ok from {acct}\n", ""

        # 1) --exclude agy-best is honored in --out ephemeral mode -> skips agy-best, hits agy-mid (auth expired),
        #    quarantines agy-mid, and spills cleanly to oai!
        res = spawner.spawn_agent(
            self.hub,
            {
                "project": "alpha", "title": "excl-test", "providers": "antigravity,codex",
                "exclude": ["agy-best"], "prompt": "run check", "out": out_p,
            },
            governor=self.gov, runner_fn=fake_runner, usage_override=self.use, accounts_override=self.accts,
        )
        self.assertTrue(res["ok"])
        self.assertNotIn("agy-best", seen)
        # First tried highest non-excluded (oai=70% vs agy-mid=35%); test explicitly forcing agy-mid first too:
        self.assertEqual(res["receipt"]["account"], "oai")

        # 2) Force agy-mid first (exclude agy-best + oai? no, add a claude/antigravity pool where agy-mid is top):
        out_p2 = os.path.join(self.tmp.name, "auth-spill.txt")
        seen.clear()
        use_auth = {
            "agy-best": {"limits": [{"key": "weekly", "used": 80}]},  # 20% left
            "agy-mid": {"limits": [{"key": "weekly", "used": 5}]},    # 95% left (picked first, auth expired!)
        }
        accts_auth = [
            {"name": "agy-best", "kind": "antigravity", "config_dir": "/tmp/agy-best"},
            {"name": "agy-mid", "kind": "antigravity", "config_dir": "/tmp/agy-mid"},
        ]
        res2 = spawner.spawn_agent(
            self.hub,
            {"project": "alpha", "title": "auth-spill", "providers": "antigravity",
             "prompt": "run auth spill", "out": out_p2},
            governor=self.gov, runner_fn=fake_runner, usage_override=use_auth, accounts_override=accts_auth,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(seen, ["agy-mid", "agy-best"])
        self.assertEqual(res2["receipt"]["account"], "agy-best")
        self.assertEqual(res2["receipt"]["auth_failed_accounts"], ["agy-mid"])
        # Subsequent status reflects agy-mid quarantined in backoff cooldown
        snap = self.gov.snapshot(self.hub, providers="antigravity", usage_override=use_auth, accounts_override=accts_auth)
        by_name = {a["name"]: a for a in snap["accounts"]}
        self.assertEqual(by_name["agy-mid"]["status"], "BACKOFF_429")
        self.assertIn("auth/OAuth expired", by_name["agy-mid"]["reason"])

    def test_exec_cli_task_handles_large_stdout_stderr_without_pipe_deadlock(self):
        """Subprocesses writing >256 KiB to both stdout & stderr must finish cleanly without hitting 64 KiB pipe deadlock."""
        noisy_bin = os.path.join(self.tmp.name, "noisy-codex.py")
        with open(noisy_bin, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "out_file = None\n"
                "args = sys.argv[1:]\n"
                "for i, a in enumerate(args):\n"
                "    if a == '-o' and i + 1 < len(args):\n"
                "        out_file = args[i + 1]\n"
                "_ = sys.stdin.read()\n"
                "# Write 300 KiB each to stdout and stderr (>4x Linux 64 KiB pipe buffer)\n"
                "sys.stdout.write('O' * 300_000)\n"
                "sys.stderr.write('E' * 300_000)\n"
                "sys.stdout.flush(); sys.stderr.flush()\n"
                "if out_file:\n"
                "    open(out_file, 'w', encoding='utf-8').write('CODEX_FINAL_ANSWER')\n"
            )
        os.chmod(noisy_bin, 0o755)
        old = os.environ.get("SB_CODEX_BIN")
        try:
            os.environ["SB_CODEX_BIN"] = noisy_bin
            t0 = time.monotonic()
            rc, out, err = spawner._exec_cli_task("codex", "oai", "prompt", cwd=self.tmp.name, model="gpt-6.2-astra", timeout_s=15)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 5.0, f"took {elapsed:.2f}s — possible pipe stall")
            self.assertEqual(out, "CODEX_FINAL_ANSWER")
            self.assertEqual(len(err), 300_000)
        finally:
            if old is None:
                os.environ.pop("SB_CODEX_BIN", None)
            else:
                os.environ["SB_CODEX_BIN"] = old


if __name__ == "__main__":
    unittest.main()
