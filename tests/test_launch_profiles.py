"""Deterministic Host launch-profile immutability, fail-closed preflight, env injection & 15s liveness tests."""
import hashlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SB_STATE"] = tempfile.mkdtemp(prefix="sblp-")

from switchboard import barrier, chains, jobs, launch_profiles  # noqa: E402
from switchboard.store import Store, now  # noqa: E402


class _FakeHub:
    def __init__(self, store):
        self.s = store
        self.vast = None
        self._no_liveness_timer = True

    def lead_of(self, pid, **_kw):
        return "chem-lead" if pid == "chemistry" else None


class LaunchProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sblp-case-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        self.store.upsert_project({"id": "chemistry", "name": "Chemistry", "lead": "chem-lead"})
        self.store.add_agent({
            "id": "chem-lead", "project": "chemistry", "title": "Chem Lead",
            "provider": "antigravity", "account": "ag1", "model": "gemini-4-neon-xhigh", "mode": "terminal",
        })
        chains.init(self.store)
        self.hub = _FakeHub(self.store)

    def test_immutability_preflight_env_flags_globs_artifacts_and_remote_shell(self):
        # Create explicit artifact files (never globs!)
        model_path = os.path.join(self.tmp, "model.tch")
        qrow_path = os.path.join(self.tmp, "qrow_final.bin")
        with open(model_path, "wb") as f:
            f.write(b"FINAL_MODEL_WEIGHTS_V1")
        with open(qrow_path, "wb") as f:
            f.write(b"QROW_PRECOMPUTED_TABLE")
        model_sha = hashlib.sha256(b"FINAL_MODEL_WEIGHTS_V1").hexdigest()

        # 1. Glob inside required_artifacts refused at creation!
        with self.assertRaisesRegex(ValueError, "LAUNCH_GLOB_FORBIDDEN"):
            launch_profiles.create_profile(self.store, "chemistry", {
                "name": "bad-glob-prof",
                "required_artifacts": [f"{self.tmp}/e00*.tch"],
            })

        # 2. Create immutable profile covering all 3 real 09:35 PST failures (PK_LAST_X0ROW, -DNEIF_ANY_WEIGHTS, --qrow explicit path)
        prof = launch_profiles.create_profile(self.store, "chemistry", {
            "name": "blast3-c4-v1",
            "description": "Pinned Blast-3 C4 launch profile",
            "env": {"PK_LAST_X0ROW": "1", "CUBLAS_WORKSPACE_CONFIG": ":4096:8"},
            "required_env_keys": ["PK_LAST_X0ROW", "MODEL_TAG"],
            "required_flags": ["-DNEIF_ANY_WEIGHTS", "--qrow"],
            "required_artifacts": [
                {"path": model_path, "sha256": model_sha[:16], "flag": "--model"},
                {"path": qrow_path, "flag": "--qrow"},
            ],
            "forbid_globs": True,
            "liveness_check_s": 15,
        }, actor="chem-lead")
        self.assertFalse(prof["idempotent"])
        self.assertEqual(prof["liveness_check_s"], 15)

        # Idempotent re-create with exact same spec succeeds
        idem = launch_profiles.create_profile(self.store, "chemistry", {
            "name": "blast3-c4-v1",
            "env": {"PK_LAST_X0ROW": "1", "CUBLAS_WORKSPACE_CONFIG": ":4096:8"},
            "required_env_keys": ["PK_LAST_X0ROW", "MODEL_TAG"],
            "required_flags": ["-DNEIF_ANY_WEIGHTS", "--qrow"],
            "required_artifacts": [
                {"path": model_path, "sha256": model_sha[:16], "flag": "--model"},
                {"path": qrow_path, "flag": "--qrow"},
            ],
            "forbid_globs": True,
            "liveness_check_s": 15,
        })
        self.assertTrue(idem["idempotent"])

        # Attempting to mutate existing profile name with different env MUST FAIL CLOSED!
        with self.assertRaisesRegex(ValueError, "PROFILE_IMMUTABLE"):
            launch_profiles.create_profile(self.store, "chemistry", {
                "name": "blast3-c4-v1",
                "env": {"PK_LAST_X0ROW": "0"},
            })

        # 3. Fail-closed preflight catches every drift class BEFORE spawn:
        # (a) Conflicting override of pinned PK_LAST_X0ROW=1 -> 0
        with self.assertRaisesRegex(ValueError, "PROFILE_ENV_CONFLICT"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", qrow_path],
                env={"PK_LAST_X0ROW": "0", "MODEL_TAG": "c4"},
            )
        # (b) Missing required extra env key MODEL_TAG
        with self.assertRaisesRegex(ValueError, "MISSING_REQUIRED_ENV"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", qrow_path],
            )
        # (c) Missing required compile/CLI flag -DNEIF_ANY_WEIGHTS
        with self.assertRaisesRegex(ValueError, "MISSING_REQUIRED_FLAG"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "--model", model_path, "--qrow", qrow_path],
                env={"MODEL_TAG": "c4"},
            )
        # (d) Dynamic glob picking e0001 instead of explicit model.tch
        with self.assertRaisesRegex(ValueError, "LAUNCH_GLOB_FORBIDDEN"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", f"{self.tmp}/e00*.tch", "--qrow", qrow_path],
                env={"MODEL_TAG": "c4"},
            )
        # (e) Wrong explicit path passed to --qrow
        with self.assertRaisesRegex(ValueError, "ARTIFACT_FLAG_MISMATCH"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", "/tmp/other.bin"],
                env={"MODEL_TAG": "c4"},
            )

        # 4. Clean invocation PASSES preflight, merges pinned env, verifies SHA-256, and renders 15s remote shell!
        pf = launch_profiles.preflight(
            self.store, "chemistry", "blast3-c4-v1",
            argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", qrow_path],
            env={"MODEL_TAG": "c4"},
        )
        self.assertTrue(pf["ok"])
        self.assertEqual(pf["merged_env"]["PK_LAST_X0ROW"], "1")
        self.assertEqual(pf["merged_env"]["MODEL_TAG"], "c4")
        self.assertEqual(len(pf["verified_artifacts"]), 2)
        self.assertIn("PK_LAST_X0ROW=1", pf["remote_shell"])
        self.assertIn("sleep 15", pf["remote_shell"])
        self.assertIn("SB_LIVENESS_INSTANT_CRASH", pf["remote_shell"])

        # 5. Tampering with artifact bytes triggers ARTIFACT_SHA_MISMATCH!
        with open(model_path, "wb") as f:
            f.write(b"CORRUPTED_WEIGHTS")
        with self.assertRaisesRegex(ValueError, "ARTIFACT_SHA_MISMATCH"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", qrow_path],
                env={"MODEL_TAG": "c4"},
            )

        # 6. Retiring profile refuses future preflight!
        with open(model_path, "wb") as f:
            f.write(b"FINAL_MODEL_WEIGHTS_V1")
        launch_profiles.retire_profile(self.store, "chemistry", "blast3-c4-v1", reason="superseded by v2")
        with self.assertRaisesRegex(ValueError, "PROFILE_RETIRED"):
            launch_profiles.preflight(
                self.store, "chemistry", "blast3-c4-v1",
                argv=["./run", "-DNEIF_ANY_WEIGHTS", "--model", model_path, "--qrow", qrow_path],
                env={"MODEL_TAG": "c4"},
            )

    def test_launch_script_env_injection_chain_preflight_barrier_and_15s_liveness(self):
        # Barrier routes opened to agents
        self.assertTrue(barrier.agent_may("GET", "/api/projects/chemistry/profiles", "chemistry"))
        self.assertTrue(barrier.agent_may("GET", "/api/projects/chemistry/profiles/p1", "chemistry"))
        self.assertTrue(barrier.agent_may("POST", "/api/projects/chemistry/profiles", "chemistry"))
        self.assertTrue(barrier.agent_may("POST", "/api/projects/chemistry/profiles/p1/retire", "chemistry"))
        self.assertTrue(barrier.agent_may("POST", "/api/projects/chemistry/profiles/p1/preflight", "chemistry"))

        launch_profiles.create_profile(self.store, "chemistry", {
            "name": "c4-pinned-v1",
            "env": {"PK_LAST_X0ROW": "1"},
            "required_flags": ["-DNEIF_ANY_WEIGHTS"],
            "liveness_check_s": 15,
        })

        chains.init(self.store)
        self.store.x(
            "INSERT OR REPLACE INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,paused,updated_at) "
            "VALUES('local_cpu','local',0,0,1800,'[]',0,?)",
            (now(),),
        )

        # chains.add rejects missing required flag BEFORE queuing!
        with self.assertRaisesRegex(ValueError, "MISSING_REQUIRED_FLAG"):
            chains.add(self.hub, {
                "pool": "local_cpu", "name": "bad-chain-flag", "project": "chemistry", "agent": "chem-lead",
                "launch_profile": "c4-pinned-v1", "argv": ["./build.sh"],
            })

        # Valid chain task stores pinned env + profile cleanly
        ct = chains.add(self.hub, {
            "pool": "local_cpu", "name": "good-chain-flag", "project": "chemistry", "agent": "chem-lead",
            "launch_profile": "c4-pinned-v1", "argv": ["./build.sh", "-DNEIF_ANY_WEIGHTS"],
        })
        self.assertEqual(ct["launch_profile"], "c4-pinned-v1")
        self.assertEqual(ct["liveness_check_s"], 15)

        # Verify jobs._launch_script injects SB_LAUNCH_PROFILE and pinned PK_LAST_X0ROW=1 via systemd-run -E!
        cfg = {"jobs": {"slice_cpu_weight": 50, "priority_projects": []}}
        h = {"name": "local", "desktop": False, "reserve": {"ram_gib": 4}}
        job = {
            "id": "job-live-1", "name": "c4-run", "project": "chemistry", "agent": "chem-lead",
            "unit": "sb-job-job-live-1.service", "cwd": "/tmp", "argv": json.dumps(["./run", "-DNEIF_ANY_WEIGHTS"]),
            "threads": 2, "mem_mib": 2048, "hours": 1.0, "launch_profile": "c4-pinned-v1",
            "env_json": json.dumps({"PK_LAST_X0ROW": "1"}),
        }
        script = jobs._launch_script(cfg, h, {"memory": {"total_mib": 65536}}, job, None)
        self.assertIn("SB_LAUNCH_PROFILE=c4-pinned-v1", script)
        self.assertIn("PK_LAST_X0ROW=1", script)

        # Test 15s post-spawn liveness check: alive, exited_ok, and instant_crash!
        ts = now()
        for jid in ("job-alive", "job-ex0", "job-crash"):
            self.store.x(
                "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,hours,state,"
                "created_at,started_at,launch_profile,liveness_check_s,liveness_status) "
                "VALUES(?,?, 'chemistry','chem-lead','local',?,'/tmp','[\"/bin/true\"]',1,1024,1.0,'running',?,?,'c4-pinned-v1',15,'pending')",
                (jid, jid, f"sb-job-{jid}.service", ts, ts),
            )

        # (a) Still running at T+15s -> alive
        r_alive = jobs._check_post_spawn_liveness(
            self.hub, cfg, h, "job-alive",
            run_on_fn=lambda _h, _s, timeout=20: (0, "ActiveState=active\nSubState=running\nResult=success\nExecMainStatus=0\n___JOURNAL_TAIL___\n", ""),
        )
        self.assertEqual(r_alive["liveness_status"], "alive")
        self.assertEqual(self.store.one("SELECT state, liveness_status FROM jobs WHERE id='job-alive'"),
                         {"state": "running", "liveness_status": "alive"})

        # (b) Clean exit 0 within 15s -> exited_ok & finished immediately
        r_ex0 = jobs._check_post_spawn_liveness(
            self.hub, cfg, h, "job-ex0",
            run_on_fn=lambda _h, _s, timeout=20: (0, "ActiveState=inactive\nSubState=dead\nResult=success\nExecMainStatus=0\n___JOURNAL_TAIL___\n", ""),
        )
        self.assertEqual(r_ex0["liveness_status"], "exited_ok")
        self.assertEqual(self.store.one("SELECT state, exit_code, liveness_status FROM jobs WHERE id='job-ex0'"),
                         {"state": "finished", "exit_code": 0, "liveness_status": "exited_ok"})

        # (c) Silent instant crash (vocab 432 vs 434 exit 134) -> instant_crash, state=failed, immediate [INSTANT_CRASH_15S] alert!
        r_cr = jobs._check_post_spawn_liveness(
            self.hub, cfg, h, "job-crash",
            run_on_fn=lambda _h, _s, timeout=20: (
                0, "ActiveState=failed\nSubState=failed\nResult=exit-code\nExecMainStatus=134\n___JOURNAL_TAIL___\nFATAL: vocab size mismatch 432 vs 434\n", "",
            ),
        )
        self.assertEqual(r_cr["liveness_status"], "instant_crash")
        row_cr = self.store.one("SELECT state, exit_code, liveness_status, reason FROM jobs WHERE id='job-crash'")
        self.assertEqual(row_cr["state"], "failed")
        self.assertEqual(row_cr["exit_code"], 134)
        self.assertEqual(row_cr["liveness_status"], "instant_crash")
        msg = self.store.one("SELECT body FROM messages WHERE to_agent='chem-lead' AND body LIKE '%INSTANT_CRASH_15S%'")
        self.assertIsNotNone(msg)
        self.assertIn("vocab size mismatch 432 vs 434", msg["body"])

    def test_remote_profile_watch_children_and_fail_regex_real_bash_execution(self):
        """Real bash execution of generated --watch-children + --fail-regex wrapper catches E184 stderr & early child exit."""
        import subprocess
        p = launch_profiles.create_profile(self.store, "chemistry", {
            "name": "vast-multiarm-v1",
            "env": {"ARM_MODE": "multi"},
            "liveness_check_s": 1,
            "watch_children": True,
            "fail_regex": r"\bE184\b|CUDA out of memory",
        })
        self.assertTrue(p["watch_children"])
        self.assertEqual(p["fail_regex"], r"\bE184\b|CUDA out of memory")

        # Execute a real 6s two-arm bash parent (with SB_WATCH_POLL_S=1): arm1 lives 2.8s (seen on polls 1 & 2),
        # emits E184 and exits early while arm2 lives 6s -> watcher catches BOTH E184 fail_regex AND early child exit!
        arm_script = "(sleep 2.8; echo 'FATAL E184 arm1 died' >&2; exit 2) & (sleep 6) & wait"
        pf = launch_profiles.preflight(
            self.store, "chemistry", "vast-multiarm-v1",
            argv=["bash", "-c", arm_script], verify_local_files=False, raise_on_fail=True,
        )
        self.assertTrue(pf["watch_children"])
        self.assertIn("SB_REMOTE_FAIL_REGEX_HIT", pf["remote_shell"])
        self.assertIn("SB_REMOTE_CHILD_EARLY_EXIT", pf["remote_shell"])

        env = dict(os.environ)
        env["SB_WATCH_POLL_S"] = "1"
        proc = subprocess.run(
            ["bash", "-c", pf["remote_shell"]],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20, env=env,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        self.assertIn("SB_LIVENESS_OK", proc.stdout)
        self.assertIn("SB_REMOTE_FAIL_REGEX_HIT", proc.stderr)
        self.assertIn("E184", proc.stderr)
        self.assertIn("SB_REMOTE_CHILD_EARLY_EXIT", proc.stderr)


if __name__ == "__main__":
    unittest.main()
