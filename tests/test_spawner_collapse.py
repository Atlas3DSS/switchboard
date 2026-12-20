"""Unit tests for switchboard/spawner.py (sb spawn, sb sweep) and switchboard/collapse.py (scale-to-zero)."""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from switchboard import barrier, collapse, nodes, quota, spawner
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

        # Once job finishes: alpha-lead STILL stays alive because lead is pinned ON (projects.lead='alpha-lead')!
        self.store.x("UPDATE jobs SET state='finished' WHERE id='job-live-1'")
        collapse.set_config(self.store, {"enabled": True})
        c_pinned = collapse.candidates(self.hub, project="alpha", now_s=self.now_s)
        self.assertEqual([c["id"] for c in c_pinned], ["alpha-w1"])

        # Unpin lead (now only an 'auto' fallback lead) -> BOTH worker AND auto lead collapse (scale to zero)!
        self.store.upsert_project({"id": "alpha", "lead": ""})
        self.hub.lead_of = lambda pid: "alpha-lead" if pid == "alpha" else None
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
            # Categorical provider ban refuses claude fail-closed at both resolve_cli_bin & _exec_cli_task
            with self.assertRaises(PermissionError):
                spawner.resolve_cli_bin("claude")
            with self.assertRaises(PermissionError):
                spawner._exec_cli_task("claude", "atlas", "--leading-dash prompt", cwd=self.tmp.name, model="sonnet", timeout_s=30)

            # Missing binary on an allowed provider raises FileNotFoundError cleanly
            os.environ["SB_CODEX_BIN"] = "definitely-nonexistent-binary-xyz"
            with self.assertRaises(FileNotFoundError):
                spawner.resolve_cli_bin("codex")

            # Point allowed provider env overrides at our real executable script
            os.environ["SB_CODEX_BIN"] = fake_bin
            os.environ["SB_ANTIGRAVITY_BIN"] = fake_bin

            self.assertEqual(spawner.resolve_cli_bin("codex"), fake_bin)
            self.assertEqual(spawner.resolve_cli_bin("antigravity"), fake_bin)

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

    def test_rate_limit_regex_ignores_traceback_numbers_and_matches_real_429(self):
        for non_429 in (
            'File "worker.py", line 1429, in run\nKeyError: "missing_col"',
            "line 429: ValueError",
            "port 8429 refused",
            "processed 429 rows before failure",
            "exit 4290",
        ):
            self.assertIsNone(spawner.RATE_LIMIT_RX.search(non_429), non_429)
        for real_429 in (
            "HTTP 429",
            "HTTP/2 429",
            "RESOURCE_EXHAUSTED (code 429): quota reached",
            "API Error: 429",
            "status_code=429",
            "429 Too Many Requests",
            "rate_limit exceeded",
        ):
            self.assertIsNotNone(spawner.RATE_LIMIT_RX.search(real_429), real_429)

        accts = [
            {"name": "acct-a", "kind": "antigravity", "config_dir": ""},
            {"name": "acct-b", "kind": "antigravity", "config_dir": ""},
            {"name": "acct-c", "kind": "antigravity", "config_dir": ""},
        ]
        use = {a["name"]: {"limits": [{"key": "session", "used": 10}, {"key": "weekly", "used": 10}]} for a in accts}

        def bug_runner(prov, acct, prompt, **kw):
            return 1, "", 'Traceback (most recent call last):\n  File "worker.py", line 1429, in run\nKeyError: "x"'

        rec = spawner.run_ephemeral_task(
            None, {"id": "tb-1", "prompt": "analyze"}, governor=self.gov, runner_fn=bug_runner,
            default_providers=("antigravity",), max_retries=4, usage_override=use, accounts_override=accts,
        )
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(rec["rate_limited_accounts"], [])
        snap = self.gov.snapshot(providers=["antigravity"], usage_override=use, accounts_override=accts)
        self.assertTrue(all(a["status"] == "READY" for a in snap["accounts"]))

    def test_sweep_reports_quota_pause_and_worker_exception_accurately(self):
        mgr = spawner.SweepManager(governor=self.gov)
        accts = [{"name": "acct-1", "kind": "antigravity", "config_dir": ""}]
        use_exhausted = {"acct-1": {"limits": [{"key": "session", "used": 100}]}}
        sw_a = mgr.start(
            self.hub,
            {"project": "alpha", "providers": ["antigravity"], "tasks": [
                {"id": "t1", "prompt": "work 1"},
                {"id": "t2", "prompt": "work 2"},
            ]},
            runner_fn=lambda *a, **kw: (0, "ok", ""),
            usage_override=use_exhausted, accounts_override=accts,
        )
        deadline = time.time() + 10
        while sw_a["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
            sw_a = mgr.get(sw_a["id"])
        self.assertEqual(sw_a["state"], "paused_quota")
        self.assertEqual(sw_a["counts"].get("pause_and_checkpoint"), 2)

        use_healthy = {"acct-1": {"limits": [{"key": "session", "used": 10}]}}
        sw_b = mgr.start(
            self.hub,
            {"project": "alpha", "providers": ["antigravity"], "tasks": [
                {"id": "t1", "prompt": "ok task"},
                {"id": "t2", "prompt_file": os.path.join(self.tmp.name, "missing_prompt.txt")},
            ]},
            runner_fn=lambda *a, **kw: (0, "ok", ""),
            usage_override=use_healthy, accounts_override=accts,
        )
        deadline = time.time() + 10
        while sw_b["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
            sw_b = mgr.get(sw_b["id"])
        self.assertEqual(sw_b["state"], "completed_with_errors")
        self.assertEqual(sw_b["counts"]["done"], 1)
        self.assertEqual(sw_b["counts"]["failed"], 1)
        self.assertEqual(sw_b["counts"]["running"], 0)
        by_id = {t["id"]: t for t in sw_b["tasks"]}
        self.assertIn("FileNotFoundError", by_id["t2"]["error"])

    def test_sweep_evicts_finished_sweeps_from_ram_and_serves_from_disk(self):
        mgr = spawner.SweepManager(governor=self.gov)
        accts = [{"name": "acct-1", "kind": "antigravity", "config_dir": ""}]
        use = {"acct-1": {"limits": [{"key": "session", "used": 5}]}}
        sids = []
        for i in range(40):
            sw = mgr.start(
                self.hub,
                {"project": "alpha", "providers": ["antigravity"],
                 "tasks": [{"id": f"t{i}", "prompt": f"p-{i}-" + ("X" * 8192)}]},
                runner_fn=lambda *a, **kw: (0, "ok", ""),
                usage_override=use, accounts_override=accts,
            )
            sids.append(sw["id"])
        deadline = time.time() + 15
        while mgr.has_running() and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(mgr._sweeps), 0)
        # Persisted sweeps remain readable via get() and list_sweeps()
        last = mgr.get(sids[-1])
        self.assertEqual(last["state"], "done")
        self.assertEqual(last["counts"]["done"], 1)
        listed_ids = {s["id"] for s in mgr.list_sweeps(project="alpha", limit=50)}
        self.assertIn(sids[-1], listed_ids)

    def test_large_antigravity_prompt_uses_stream_json_and_codex_cleans_tempfile_on_popen_error(self):
        fake_agy = os.path.join(self.tmp.name, "fake-agy-stream.py")
        with open(fake_agy, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "assert '--input-format' in sys.argv and 'stream-json' in sys.argv\n"
                "assert '--output-format' in sys.argv\n"
                "line = sys.stdin.readline()\n"
                "msg = json.loads(line)\n"
                "content = msg['message']['content']\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'c1'}))\n"
                "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'LEN:{len(content)}'}}))\n"
            )
        os.chmod(fake_agy, 0o755)
        old_agy = os.environ.get("SB_ANTIGRAVITY_BIN")
        old_codex = os.environ.get("SB_CODEX_BIN")
        old_tmpdir = os.environ.get("TMPDIR")
        subtmp = os.path.join(self.tmp.name, "codex-leak-check")
        os.makedirs(subtmp, exist_ok=True)
        try:
            os.environ["SB_ANTIGRAVITY_BIN"] = fake_agy
            big_prompt = "A" * 140_000
            rc, out, err = spawner._exec_cli_task("antigravity", "antigravity", big_prompt, cwd=self.tmp.name, timeout_s=15)
            self.assertEqual(rc, 0, err)
            self.assertEqual(out, "LEN:140000")

            # Codex Popen failure must clean up sb-codex-out-*.txt temp files
            os.environ["TMPDIR"] = subtmp
            tempfile.tempdir = subtmp
            os.environ["SB_CODEX_BIN"] = os.path.join(subtmp, "missing-codex-bin")
            with mock.patch.object(spawner, "resolve_cli_bin", return_value=os.path.join(subtmp, "missing-codex-bin")):
                for _ in range(5):
                    with self.assertRaises(OSError):
                        spawner._exec_cli_task("codex", "oai", "hello", cwd=self.tmp.name, timeout_s=10)
            leaked = [fn for fn in os.listdir(subtmp) if fn.startswith("sb-codex-out-")]
            self.assertEqual(leaked, [])
        finally:
            tempfile.tempdir = None
            for k, v in (("SB_ANTIGRAVITY_BIN", old_agy), ("SB_CODEX_BIN", old_codex), ("TMPDIR", old_tmpdir)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_wake_project_lead_preserves_concurrently_collapsed_agent(self):
        self.store.x(
            "INSERT INTO projects(id,name,archived,paused,lead,updated_at) VALUES(?,?,0,0,?,?)",
            ("beta", "Beta", "beta-lead", now()),
        )
        old_ts = iso_from_epoch(self.now_s - 7200)
        for aid, pid in (("alpha-lead", "alpha"), ("beta-lead", "beta")):
            self.store.x(
                "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,paused,gone,state,last_activity,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
                (aid, pid, aid, "antigravity", "agy-mid", "gemini-4-neon-high", "terminal", f"sid-{aid}", old_ts, old_ts),
            )
        collapse.collapse_agent(self.hub, "alpha-lead", reason="idle")
        self.assertIn("alpha-lead", collapse.archived(self.store))

        class InterleavingGov(quota.QuotaGovernor):
            def lease(inner_self, *args, **kwargs):
                collapse.collapse_agent(self.hub, "beta-lead", reason="idle")
                return super().lease(*args, **kwargs)

        res = collapse.wake_project_lead(
            self.hub, "alpha", providers="antigravity", governor=InterleavingGov(),
            usage_override=self.use, accounts_override=self.accts,
        )
        self.assertTrue(res["ok"])
        arc = collapse.archived(self.store)
        self.assertNotIn("alpha-lead", arc)
        self.assertIn("beta-lead", arc)
        self.assertEqual(self.store.agent("beta-lead")["gone"], 1)

    def test_orphaned_on_disk_running_sweep_reconciles_on_get_list_cancel_and_startup(self):
        mgr = spawner.SweepManager(governor=self.gov)
        sdir = spawner.sweeps_dir()

        def write_orphan(sid, tasks):
            doc = {
                "id": sid, "project": "alpha", "created_by": "owner", "state": "running",
                "providers": ["antigravity"], "max_per_account": 2, "max_concurrency": 4,
                "blind": False, "total": len(tasks),
                "counts": {"pending": 0, "running": sum(1 for t in tasks if t["status"] == "running"),
                           "done": sum(1 for t in tasks if t["status"] == "done"),
                           "skipped_checkpoint": 0, "failed": 0, "cancelled": 0},
                "by_account": {}, "created_at": now(), "finished_at": None, "tasks": tasks,
            }
            p = os.path.join(sdir, f"{sid}.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            return p

        # Prepare a verified checkpoint for one orphaned task
        chk_out = os.path.join(self.tmp.name, "t_chk.txt")
        data = b"verified output\n"
        with open(chk_out, "wb") as f:
            f.write(data)
        with open(spawner.receipt_path_for(chk_out), "w", encoding="utf-8") as f:
            json.dump({"ok": True, "out_sha256": hashlib.sha256(data).hexdigest(),
                       "account": "agy-best", "provider": "antigravity"}, f)

        # 1. get() reconciles mixed orphaned sweep (1 done, 1 recovered via checkpoint, 1 interrupted)
        p1 = write_orphan("sweep-orphan-1", [
            {"id": "t1", "status": "done", "account": "oai", "provider": "codex", "out": None},
            {"id": "t2", "status": "running", "account": None, "provider": None, "out": chk_out},
            {"id": "t3", "status": "running", "account": None, "provider": None, "out": os.path.join(self.tmp.name, "missing.txt")},
        ])
        r1 = mgr.get("sweep-orphan-1")
        self.assertEqual(r1["state"], "interrupted")
        self.assertIsNotNone(r1["finished_at"])
        self.assertEqual(r1["counts"]["running"], 0)
        self.assertEqual(r1["counts"]["done"], 2)
        self.assertEqual(r1["counts"]["interrupted"], 1)
        by_id = {t["id"]: t for t in r1["tasks"]}
        self.assertEqual(by_id["t2"]["status"], "done")
        self.assertEqual(by_id["t2"]["account"], "agy-best")
        self.assertEqual(by_id["t3"]["status"], "interrupted")
        self.assertIn("hub restart", by_id["t3"]["error"])
        # Persisted on disk too
        disk1 = json.loads(open(p1, "r", encoding="utf-8").read())
        self.assertEqual(disk1["state"], "interrupted")

        # 2. cancel() reconciles an orphaned running sweep instead of raising LookupError
        write_orphan("sweep-orphan-2", [{"id": "t1", "status": "running", "out": None}])
        r2 = mgr.cancel("sweep-orphan-2")
        self.assertEqual(r2["state"], "interrupted")
        self.assertEqual(r2["counts"]["running"], 0)

        # 3. reconcile_orphaned() marks an orphaned sweep whose tasks all have valid checkpoints as 'done'
        write_orphan("sweep-orphan-3", [{"id": "t1", "status": "running", "out": chk_out}])
        fixed = mgr.reconcile_orphaned()
        self.assertIn("sweep-orphan-3", fixed)
        self.assertEqual(mgr.get("sweep-orphan-3")["state"], "done")

        # 4. list_sweeps() reconciles orphaned running sweeps on disk
        write_orphan("sweep-orphan-4", [{"id": "t1", "status": "pending", "out": None}])
        listed = {s["id"]: s for s in mgr.list_sweeps(project="alpha", limit=20)}
        self.assertEqual(listed["sweep-orphan-4"]["state"], "interrupted")
        self.assertEqual(listed["sweep-orphan-4"]["counts"]["pending"], 0)

    def test_wake_project_lead_updates_model_on_provider_switch_and_preserves_lead_identity(self):
        from switchboard import terminals
        old_ts = iso_from_epoch(self.now_s - 7200)
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,cwd,paused,gone,state,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-lead", "alpha", "Lead", "antigravity", "agy-mid", "gemini-4-neon-high", "terminal", "sid-lead", self.tmp.name, old_ts, old_ts),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,cwd,paused,gone,state,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
            ("alpha-w1", "alpha", "Worker", "antigravity", "agy-mid", "gemini-4-neon-high", "terminal", "sid-w1", self.tmp.name, old_ts, old_ts),
        )
        # Simulate Hub.lead_of falling back to remaining live worker once lead has gone=1
        def fallback_lead_of(pid):
            p = self.store.project(pid)
            if p and p.get("lead"):
                la = self.store.agent(p["lead"])
                if la and not la.get("gone"):
                    return p["lead"]
            live = [a for a in self.store.agents() if a.get("project") == pid and not a.get("gone")]
            return live[0]["id"] if live else None

        self.hub.lead_of = fallback_lead_of
        # Pinned lead is exempt from idle run_collapse (only unpinned worker collapses)
        r_idle = collapse.run_collapse(self.hub, project="alpha", now_s=self.now_s)
        self.assertEqual([c["id"] for c in r_idle["collapsed"]], ["alpha-w1"])
        self.assertEqual(self.store.agent("alpha-lead")["gone"], 0)
        # Re-open worker and test explicit lead collapse followed by worker collapse: worker never promoted to is_lead
        self.store.set_agent("alpha-w1", gone=0, state="idle")
        collapse._archive_pop(self.store, "alpha-w1")
        collapse.collapse_agent(self.hub, "alpha-lead", reason="manual")
        collapse.run_collapse(self.hub, project="alpha", now_s=self.now_s)
        arc = collapse.archived(self.store)
        self.assertTrue(arc["alpha-lead"]["is_lead"])
        self.assertFalse(arc["alpha-w1"]["is_lead"])

        # Cross-provider wake (antigravity -> codex) wakes alpha-lead with a codex-compatible model
        rw = iso_from_epoch(self.now_s + 86400)
        use_codex_best = {
            "agy-mid": {"limits": [{"key": "weekly", "used": 95, "resets": rw}]},
            "oai": {"limits": [{"key": "weekly", "used": 10, "resets": rw}]},
        }
        accts = [
            {"name": "agy-mid", "kind": "antigravity", "config_dir": "/tmp/agy-mid"},
            {"name": "oai", "kind": "codex", "config_dir": "/tmp/oai"},
        ]
        res = collapse.wake_project_lead(
            self.hub, "alpha", providers="antigravity,codex", governor=self.gov,
            usage_override=use_codex_best, accounts_override=accts,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["agent"]["id"], "alpha-lead")
        self.assertEqual(res["chosen_provider"], "codex")
        woken = self.store.agent("alpha-lead")
        self.assertEqual(woken["model"], spawner._pick_model("codex"))
        argv = terminals.launch_argv(woken)
        self.assertNotIn("gemini-4-neon-high", argv)

    def test_reconcile_ignores_non_dict_sweep_json_and_handles_write_failure(self):
        # Regression (GATE_2A bugs #2 and #3):
        # 1) A sweep JSON file containing a JSON array `[]` (or non-dict JSON) must never raise AttributeError.
        # 2) If atomic disk write fails (OSError), reconcile_orphaned() must NOT report that sweep as reconciled.
        from unittest import mock

        mgr = spawner.SweepManager(governor=self.gov)
        sdir = spawner.sweeps_dir()
        with open(os.path.join(sdir, "sweep-array.json"), "w", encoding="utf-8") as f:
            f.write("[]\n")
        with open(os.path.join(sdir, "sweep-scalar.json"), "w", encoding="utf-8") as f:
            f.write("123\n")

        # Valid orphaned running sweep alongside non-dict JSON files
        orphan_path = os.path.join(sdir, "sweep-real-orphan.json")
        orphan_doc = {
            "id": "sweep-real-orphan", "project": "alpha", "created_by": "owner", "state": "running",
            "providers": ["antigravity"], "max_per_account": 2, "max_concurrency": 2,
            "blind": False, "total": 1, "counts": {"running": 1}, "by_account": {},
            "created_at": now(), "finished_at": None,
            "tasks": [{"id": "t1", "status": "running", "out": None}],
        }
        with open(orphan_path, "w", encoding="utf-8") as f:
            json.dump(orphan_doc, f)

        # Inject OSError on atomic write -> non-dict files skipped safely AND failed write NOT reported as fixed!
        with mock.patch.object(spawner, "_atomic_write_bytes", side_effect=OSError("disk full")):
            fixed_fail = mgr.reconcile_orphaned()
        self.assertEqual(fixed_fail, [])
        self.assertEqual(json.loads(open(orphan_path, encoding="utf-8").read())["state"], "running")

        # Non-dict files do not break list_sweeps(), get(), or cancel()
        self.assertIsInstance(mgr.list_sweeps(limit=20), list)
        with self.assertRaises(LookupError):
            mgr.get("sweep-array")
        with self.assertRaises(LookupError):
            mgr.cancel("sweep-array")

        # Once disk writes succeed, reconcile_orphaned() reconciles the valid orphan cleanly while skipping []/123
        with open(orphan_path, "w", encoding="utf-8") as f:
            json.dump(orphan_doc, f)
        fixed_ok = mgr.reconcile_orphaned()
        self.assertEqual(fixed_ok, ["sweep-real-orphan"])
        self.assertEqual(json.loads(open(orphan_path, encoding="utf-8").read())["state"], "interrupted")

    def test_hub_start_binds_port_before_reconciling_orphaned_sweeps(self):
        # Regression (GATE_2A bug #4): a second accidental hub starting on an already-bound port must fail at
        # socket bind BEFORE calling reconcile_orphaned(), leaving the live hub's running sweeps untouched.
        import socket
        from unittest import mock
        from switchboard import hub as hubmod, shared as sharedmod, terminals as termmod

        sdir = spawner.sweeps_dir()
        live_path = os.path.join(sdir, "sweep-live-hub.json")
        live_doc = {
            "id": "sweep-live-hub", "project": "alpha", "created_by": "owner", "state": "running",
            "providers": ["antigravity"], "max_per_account": 2, "max_concurrency": 2,
            "blind": False, "total": 1, "counts": {"running": 1}, "by_account": {},
            "created_at": now(), "finished_at": None,
            "tasks": [{"id": "t1", "status": "running", "out": None}],
        }
        with open(live_path, "w", encoding="utf-8") as f:
            json.dump(live_doc, f)

        # Occupy an ephemeral loopback port to simulate an already-running live hub
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]

        old_rg, old_out, old_lo = sharedmod.read_grants, sharedmod.outside, sharedmod.lead_of
        with mock.patch.object(termmod, "PTY_DIR", os.path.join(self.tmp.name, "pty")):
            hub2 = hubmod.Hub(Store(os.path.join(self.tmp.name, "hub2.db")))
        hub2.sweeps = spawner.SweepManager(governor=self.gov)
        # Keep background loops inert during this socket-bind/reconcile unit test
        hub2.loop = lambda fn, every: None
        hub2.vast.start_loop = lambda: None
        try:
            try:
                with self.assertRaises(OSError):
                    hub2.start(host="127.0.0.1", port=busy_port)
                # Live hub's running sweep on disk MUST still be `running` (untouched!)
                with open(live_path, encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["state"], "running")
            finally:
                sock.close()

            # Once the port is free, Hub.start(port=...) binds first and THEN reconciles orphaned sweeps
            srv = hub2.start(host="127.0.0.1", port=busy_port)
            try:
                self.assertIsNotNone(srv)
                with open(live_path, encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["state"], "interrupted")
            finally:
                hub2.stop_flag.set()
                srv.server_close()
        finally:
            hub2.s.db.close()
            sharedmod.read_grants = old_rg
            sharedmod.outside = old_out
            sharedmod.lead_of = old_lo

    def test_ephemeral_task_captures_error_tail_and_spills_cyber_policy_refusal(self):
        # 1) Long stderr banner (~500 bytes) before actual failure reason must preserve the tail in receipt.error
        banner = "OpenAI Codex CLI v0.99 header line\n" * 16  # >500 bytes
        real_err = "FATAL_TAIL_REASON: model returned invalid schema"

        def fail_with_banner(provider, account, prompt, **kw):
            return 1, "", banner + "\n" + real_err

        out1 = os.path.join(self.tmp.name, "banner_fail.txt")
        rec1 = spawner.run_ephemeral_task(
            self.hub, {"id": "t-banner", "prompt": "audit code", "out": out1, "providers": ["codex"]},
            governor=self.gov, runner_fn=fail_with_banner,
            usage_override=self.use, accounts_override=self.accts,
        )
        self.assertFalse(rec1["ok"])
        self.assertIn("FATAL_TAIL_REASON", rec1["error"])
        self.assertLessEqual(len(rec1["error"]), 400)

        # 2) cyber_policy / flagged for possible cybersecurity risk spills cleanly to next eligible provider
        seen = []
        rw = iso_from_epoch(self.now_s + 86400)
        codex_first_use = {
            "oai": {"limits": [{"key": "weekly", "used": 5, "resets": rw}]},
            "agy-best": {"limits": [{"key": "weekly", "used": 40, "resets": rw}]},
        }

        def refuse_codex_then_succeed(provider, account, prompt, **kw):
            seen.append((provider, account))
            if provider == "codex":
                return 1, "", banner + "\nError: cyber_policy — flagged for possible cybersecurity risk"
            return 0, "CLEAN_AUDIT_OUTPUT\n", ""

        out2 = os.path.join(self.tmp.name, "spill_refusal.txt")
        rec2 = spawner.run_ephemeral_task(
            self.hub, {"id": "t-refusal", "prompt": "audit collar code", "out": out2,
                       "providers": ["codex", "antigravity"]},
            governor=self.gov, runner_fn=refuse_codex_then_succeed,
            usage_override=codex_first_use, accounts_override=self.accts,
        )
        self.assertTrue(rec2["ok"])
        self.assertEqual(rec2["provider"], "antigravity")
        self.assertIn("codex", rec2["refused_providers"])
        self.assertEqual([p for p, _ in seen], ["codex", "antigravity"])
        with open(out2, encoding="utf-8") as f:
            self.assertEqual(f.read(), "CLEAN_AUDIT_OUTPUT\n")

    def test_role_pinned_agents_exempt_from_idle_collapse(self):
        """Any agent with a role toggled ON (lead, architect, illustrator, pinned seat) never collapses due to idle."""
        old_ts = iso_from_epoch(self.now_s - 24 * 3600)
        self.store.upsert_project({"id": "alpha", "lead": ""})
        for aid, mode in (
            ("alpha-lead", "terminal"),
            ("alpha-arch", "terminal"),
            ("alpha-illus", "terminal"),
            ("alpha-tasker", "terminal"),
            ("alpha-worker", "terminal"),
            ("alpha-obs", "observed"),
        ):
            self.store.x(
                "INSERT INTO agents(id,project,title,provider,account,model,mode,session_id,paused,gone,state,last_activity,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,0,0,'idle',?,?)",
                (aid, "alpha", aid, "antigravity", "agy-mid", "gemini-4-neon-high", mode, f"sid-{aid}", old_ts, old_ts),
            )
        nodes.set_mark(self.hub, "alpha", "lead", "alpha-lead", True)
        nodes.set_mark(self.hub, "alpha", "architect", "alpha-arch", True)
        nodes.set_mark(self.hub, "alpha", "illustrator", "alpha-illus", True)
        nodes.set_seat(self.hub, "alpha", "tasker", {"agent": "alpha-tasker"})

        collapse.set_config(self.store, {"enabled": True})
        st = collapse.status(self.hub, project="alpha")
        rp = {x["id"]: x["roles"] for x in st["role_pinned"]}
        self.assertEqual(rp, {
            "alpha-lead": ["lead"],
            "alpha-arch": ["architect"],
            "alpha-illus": ["illustrator"],
            "alpha-tasker": ["tasker"],
        })

        collapsed = collapse.tick(self.hub, now_s=self.now_s)
        self.assertEqual([c["id"] for c in collapsed], ["alpha-worker"])
        for kept in ("alpha-lead", "alpha-arch", "alpha-illus", "alpha-tasker", "alpha-obs"):
            self.assertEqual(self.store.agent(kept)["gone"], 0, f"{kept} should stay alive")

        nodes.set_mark(self.hub, "alpha", "architect", "alpha-arch", False)
        nodes.set_mark(self.hub, "alpha", "illustrator", "alpha-illus", False)
        collapsed2 = collapse.tick(self.hub, now_s=self.now_s)
        self.assertEqual({c["id"] for c in collapsed2}, {"alpha-arch", "alpha-illus"})
        self.assertEqual(self.store.agent("alpha-lead")["gone"], 0)
        self.assertEqual(self.store.agent("alpha-tasker")["gone"], 0)

        nodes.set_mark(self.hub, "alpha", "lead", "alpha-lead", False)
        collapsed3 = collapse.tick(self.hub, now_s=self.now_s)
        self.assertEqual([c["id"] for c in collapsed3], ["alpha-lead"])
        self.assertEqual(self.store.agent("alpha-tasker")["gone"], 0)


if __name__ == "__main__":
    unittest.main()
