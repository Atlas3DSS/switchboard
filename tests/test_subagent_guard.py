"""Unit & adversarial tests for Switchboard PreToolUse subagent hard lock + Pre-LLM NLP spawn router."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from switchboard import barrier, nlp_router, subagent_guard
from switchboard.store import Store

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRETOOL_GUARD_BIN = os.path.join(REPO_ROOT, "bin", "sb-pretool-guard")


class TestSubagentGuardAndNlpRouter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sbsubguard-")
        self.addCleanup(self.tmp.cleanup)
        self.s = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.s.db.close)
        self.s.x("INSERT INTO projects(id, name, match) VALUES(?,?,?)", ("alpha", "alpha", "{}"))
        self.s.x("INSERT INTO projects(id, name, match) VALUES(?,?,?)", ("switchboard", "switchboard", "{}"))
        self.s.x(
            "INSERT INTO agents(id, project, provider, mode, state, account) VALUES(?,?,?,?,?,?)",
            ("alpha-lead", "alpha", "antigravity", "terminal", "idle", "antigravity-1"),
        )
        self.s.x(
            "INSERT INTO agents(id, project, provider, mode, state, account) VALUES(?,?,?,?,?,?)",
            ("sb-lead", "switchboard", "antigravity", "terminal", "idle", "antigravity-1"),
        )

    def test_pretool_blocks_all_internal_subagent_tools_and_allows_cleanup(self):
        for tool, args in (
            ("invoke_subagent", {"TypeName": "research", "Role": "Auditor", "Prompt": "check codebase"}),
            ("define_subagent", {"Name": "x", "Description": "d", "SystemPrompt": "s"}),
            ("run_workflow", {"Description": "fan out", "Script": "pass"}),
            ("swarm", {"action": "add", "name": "w1", "brief": "work"}),
            ("Agent", {"prompt": "audit", "subagent_type": "Explore"}),
            ("Task", {"prompt": "audit"}),
            ("Subagent", {"prompt": "audit"}),
            ("TeamCreate", {"team_name": "t"}),
        ):
            reason = subagent_guard.check_tool(tool, args, agent_id="alpha-lead", state_dir=self.tmp.name)
            self.assertIsNotNone(reason, f"{tool} must be blocked")
            self.assertIn("BLOCKED BY SWITCHBOARD SUBAGENT LOCK", reason)

        # Cleanup / status tools remain allowed so legacy subagents can be killed cleanly
        for tool, args in (
            ("manage_subagents", {"Action": "kill_all"}),
            ("send_message", {"Recipient": "abc", "Message": "stop"}),
            ("swarm", {"action": "kill", "name": "w1"}),
            ("swarm", {"action": "status"}),
            ("read_file", {"Path": os.path.join(REPO_ROOT, "README.md")}),
        ):
            self.assertIsNone(
                subagent_guard.check_tool(tool, args, agent_id="alpha-lead", state_dir=self.tmp.name),
                f"{tool} should be allowed",
            )

        # Ephemeral workers with SB_AGENT unset are STILL locked against recursive subagents
        self.assertIsNotNone(
            subagent_guard.check_tool("invoke_subagent", {"Prompt": "recurse"}, agent_id="", state_dir=self.tmp.name)
        )
        # Human owner shell (SB_AGENT=owner) is never locked out of their own shell
        self.assertIsNone(
            subagent_guard.check_tool("invoke_subagent", {"Prompt": "hi"}, agent_id="owner", state_dir=self.tmp.name)
        )

    def test_shell_cli_spawn_bypass_lock(self):
        blocked_cmds = [
            'agy -p "audit this file"',
            'HOME=/tmp agy --print "spawn worker"',
            'claude -p "review repo"',
            'codex exec "fix bug"',
            'ls && agy -i "start interactive agent"',
        ]
        for cmd in blocked_cmds:
            r = subagent_guard.check_tool("run_command", {"CommandLine": cmd}, agent_id="alpha-lead", state_dir=self.tmp.name)
            self.assertIsNotNone(r, f"direct CLI spawn should be blocked: {cmd}")

        allowed_cmds = [
            'sb spawn --provider antigravity --prompt "bounded work"',
            'sb sweep --name test --tasks tasks.json',
            'agy --help',
            'agy usage',
            'agy models',
            'agy -p "/usage"',
            'claude --version',
            'codex --help',
            'python3 -m unittest tests.test_subagent_guard',
            'echo "agy -p is blocked"',
        ]
        for cmd in allowed_cmds:
            r = subagent_guard.check_tool("run_command", {"CommandLine": cmd}, agent_id="alpha-lead", state_dir=self.tmp.name)
            self.assertIsNone(r, f"safe command should be allowed: {cmd}")

    def test_nlp_router_trivial_loop_context_negation_compute_and_silo(self):
        # 1. High-round re-audit with NEGATED defects (0-CRIT, 0-leak) -> BLOCK_TRIVIAL_LOOP
        r1 = nlp_router.classify_spawn(
            "Launch Re-Audit #17 after 13 consecutive 0-CRIT and 0-leak rounds to check subtle style",
            role="Blind Re-Auditor 17", project="alpha",
        )
        self.assertEqual(r1["decision"], "BLOCK_TRIVIAL_LOOP")
        self.assertFalse(r1["allow"])
        self.assertEqual(r1["affirmative_defects"], [])
        self.assertTrue(len(r1["negated_defects"]) >= 1)
        self.assertLess(r1["latency_ms"], 50.0)

        # 2. Trivial XML-tag / 0.001% edge -> BLOCK_TRIVIAL_LOOP
        r2 = nlp_router.classify_spawn(
            "Check random xml tag in 0.001% of cases and fix cosmetic formatting nit",
            role="Edge Auditor", project="alpha",
        )
        self.assertEqual(r2["decision"], "BLOCK_TRIVIAL_LOOP")
        self.assertFalse(r2["allow"])

        # 3. Real affirmative CRIT even on high round -> ALLOW_SB_SPAWN (never false-blocks real CRITs!)
        r3 = nlp_router.classify_spawn(
            "Re-Audit #7 found CRIT-1 train/eval data leak in MBPP split; remediate and re-verify",
            role="Remediation Builder", project="alpha", timeout_s=25200,
        )
        self.assertEqual(r3["decision"], "ALLOW_SB_SPAWN")
        self.assertTrue(r3["allow"])
        self.assertEqual(r3["capped_timeout_s"], 1800)  # 7h capped deterministically to 30m!

        # 4. Deterministic compute-only task -> ROUTE_TO_SB_RUN
        r4 = nlp_router.classify_spawn(
            "Run python3 benchmark sweep on GPU and compute sha256sum",
            role="Runner", project="alpha",
        )
        self.assertEqual(r4["decision"], "ROUTE_TO_SB_RUN")
        self.assertFalse(r4["allow"])

        # 5. Cross-silo duplicate -> ROUTE_TO_SILO (configured silo topology)
        topo = {
            "alpha": {
                "lead": "alpha-lead",
                "paths": ("/alpha",),
                "keywords": ("alpha", "experiment"),
            },
            "engine-core": {
                "lead": "core-lead",
                "paths": ("/engine-core",),
                "keywords": ("engine-core", "vulkan", "renderer"),
            },
        }
        r5 = nlp_router.classify_spawn(
            "Implement Vulkan fix in /engine-core renderer",
            role="Builder", project="alpha", topology=topo,
        )
        self.assertEqual(r5["decision"], "ROUTE_TO_SILO")
        self.assertFalse(r5["allow"])
        self.assertEqual(r5["target_project"], "engine-core")
        self.assertEqual(r5["target_lead"], "core-lead")

        # 6. Concurrency cap -> BLOCK_CONCURRENCY_CAP
        r6 = nlp_router.classify_spawn(
            "Design clean experiment 6 ablations",
            role="Researcher", project="alpha", active_workers=4, max_active_workers=4,
        )
        self.assertEqual(r6["decision"], "BLOCK_CONCURRENCY_CAP")
        self.assertFalse(r6["allow"])

    def test_barrier_and_owner_only_policy_cannot_be_disabled_by_agents(self):
        self.assertFalse(barrier.agent_may("POST", "/api/subagent-lock", project="switchboard"))
        self.assertFalse(barrier.agent_may("POST", "/api/subagent-lock", project="alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/subagent-lock", project="alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/subagent-lock/classify", project="alpha"))

        with self.assertRaises(PermissionError):
            subagent_guard.set_policy(self.s, {"enabled": False}, actor="alpha-lead")
        with self.assertRaises(PermissionError):
            subagent_guard.set_policy(self.s, {"exempt_agent_add": "sb-lead"}, actor="sb-lead")

        # Owner CAN exempt or adjust caps
        pol = subagent_guard.set_policy(
            self.s, {"exempt_agent_add": "alpha-lead", "max_timeout_s": 1200}, actor="owner"
        )
        self.assertEqual(pol["max_timeout_s"], 1200)
        self.assertIn("alpha-lead", pol["exempt_agents"])
        self.assertIsNone(
            subagent_guard.check_tool("invoke_subagent", {"Prompt": "ok"}, agent_id="alpha-lead", state_dir=self.tmp.name)
        )
        # Re-lock by owner
        subagent_guard.set_policy(self.s, {"exempt_agent_remove": "alpha-lead"}, actor="owner")
        self.assertIsNotNone(
            subagent_guard.check_tool("invoke_subagent", {"Prompt": "nope"}, agent_id="alpha-lead", state_dir=self.tmp.name)
        )

    def test_pretool_guard_cli_json_contract_antigravity_and_claude(self):
        env = dict(os.environ, SB_AGENT="alpha-lead", SB_STATE=self.tmp.name)
        # Antigravity PreToolUse payload -> decision=deny + NLP Monkey-Bound filter message
        agy_in = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {"TypeName": "research", "Role": "Re-Auditor", "Prompt": "Check random xml tag in 0.001% of cases"},
            },
            "cwd": self.tmp.name,
        })
        p1 = subprocess.run([sys.executable, PRETOOL_GUARD_BIN], input=agy_in, text=True, capture_output=True, env=env)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1.get("decision"), "deny")
        self.assertIn("MONKEY-BOUND FILTER", d1.get("reason", ""))

        # Claude Code PreToolUse payload -> permissionDecision=deny
        cl_in = json.dumps({
            "tool_name": "Agent",
            "tool_input": {"prompt": "Investigate issue", "subagent_type": "general-purpose"},
            "cwd": self.tmp.name,
        })
        p2 = subprocess.run([sys.executable, PRETOOL_GUARD_BIN], input=cl_in, text=True, capture_output=True, env=env)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertEqual(d2["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("SWITCHBOARD SUBAGENT LOCK", d2["hookSpecificOutput"]["permissionDecisionReason"])

        # Verify denial was logged to subagent-guard.jsonl
        blocks = subagent_guard.recent_blocks(limit=10, state_dir=self.tmp.name)
        self.assertGreaterEqual(len(blocks), 2)

    def test_ensure_box_guard_installs_and_upgrades_subagent_matchers(self):
        from switchboard import antigravity
        ah = os.path.join(self.tmp.name, "hooks.json")
        cs = os.path.join(self.tmp.name, "settings.json")
        # Seed stale PreToolUse matchers lacking subagent tools
        with open(ah, "w") as f:
            json.dump({"switchboard-pretool-guard": {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": PRETOOL_GUARD_BIN, "timeout": 5}]}]}}, f)
        with open(cs, "w") as f:
            json.dump({"hooks": {"PreToolUse": [{"matcher": "Bash|Read", "hooks": [{"type": "command", "command": PRETOOL_GUARD_BIN, "timeout": 5}]}]}}, f)
        changed = antigravity.ensure_box_guard(agy_hooks_path=ah, claude_settings_path=cs, guard_bin=PRETOOL_GUARD_BIN)
        self.assertEqual(changed, ["antigravity", "claude"])
        self.assertEqual(antigravity.ensure_box_guard(agy_hooks_path=ah, claude_settings_path=cs, guard_bin=PRETOOL_GUARD_BIN), [])
        with open(ah) as f:
            h = json.load(f)
        agy_matcher = h["switchboard-pretool-guard"]["PreToolUse"][0]["matcher"]
        for tok in ("invoke_subagent", "define_subagent", "run_workflow", "swarm"):
            self.assertIn(tok, agy_matcher)
        with open(cs) as f:
            c = json.load(f)
        self.assertEqual(len(c["hooks"]["PreToolUse"]), 1)
        cl_matcher = c["hooks"]["PreToolUse"][0]["matcher"]
        for tok in ("Agent", "Task", "Subagent", "dispatch_agent", "TeamCreate"):
            self.assertIn(tok, cl_matcher)


if __name__ == "__main__":
    unittest.main()
