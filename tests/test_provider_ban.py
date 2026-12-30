"""Unit & adversarial tests for switchboard/provider_ban.py (network-wide categorical Claude hard-block)."""
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from switchboard import (
    barrier,
    collapse,
    helpers,
    memory,
    nlp_router,
    nodes,
    provider_ban,
    quota,
    runner,
    spawner,
    subagent_guard,
)
from switchboard.hub import Hub
from switchboard.store import Store, iso_from_epoch, now

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOX_GUARD_BIN = os.path.join(REPO_ROOT, "bin", "sb-pretool-guard")


class TestProviderBan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sbpban-")
        self.addCleanup(self.tmp.cleanup)
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name
        self.addCleanup(self._restore_env)
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(self.store.db.close)
        self.hub = Hub(self.store)
        self.store.upsert_project({"id": "chemistry", "name": "chemistry"})
        self.store.upsert_project({"id": "alpha", "name": "alpha"})
        self.gov = quota.QuotaGovernor()
        self.now_s = 1_765_500_000.0
        r5 = iso_from_epoch(self.now_s + 3600)
        rw = iso_from_epoch(self.now_s + 86400)
        self.accts = [
            {"name": "atlas", "kind": "claude", "config_dir": "/tmp/atlas"},
            {"name": "agy-a", "kind": "antigravity", "config_dir": "/tmp/agy-a"},
            {"name": "oai", "kind": "codex", "config_dir": "/tmp/oai"},
        ]
        self.use = {
            "atlas": {"read_at": iso_from_epoch(self.now_s), "stale": False, "error": None,
                      "limits": [{"key": "session", "used": 0, "resets": r5}, {"key": "weekly", "used": 0, "resets": rw}]},
            "agy-a": {"read_at": iso_from_epoch(self.now_s), "stale": False, "error": None,
                      "limits": [{"key": "session", "used": 10, "resets": r5}, {"key": "weekly", "used": 20, "resets": rw}]},
            "oai": {"read_at": iso_from_epoch(self.now_s), "stale": False, "error": None,
                    "limits": [{"key": "weekly", "used": 30, "resets": rw}]},
        }

    def _restore_env(self):
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state

    def test_fail_closed_defaults_aliases_and_owner_only_policy(self):
        pol = provider_ban.get_policy(self.store)
        self.assertIn("claude", pol["banned"])
        for alias in ("claude", "Claude", "anthropic", "ANTHROPIC", "claude-code", "claudecode"):
            self.assertTrue(provider_ban.is_banned(alias, self.store), f"{alias} must be banned")
        for allowed in ("antigravity", "codex", "hermes", "atlas-ingine"):
            self.assertFalse(provider_ban.is_banned(allowed, self.store), f"{allowed} must stay allowed")
        for bad_model in ("claude-opus-5-5", "claude-fable-5-2", "sonnet", "haiku", "opus", "fable", "anthropic/claude-3-5-sonnet"):
            self.assertTrue(provider_ban.is_banned_model(bad_model, self.store), f"{bad_model} must be banned")
        for ok_model in ("gemini-4-neon-high", "gpt-6.3-astra", "deepseek/deepseek-v4-pro", "qwen3.5-4b"):
            self.assertFalse(provider_ban.is_banned_model(ok_model, self.store), f"{ok_model} must stay allowed")

        # Agents (including switchboard maintainers) cannot mutate provider-ban policy
        with self.assertRaises(PermissionError):
            provider_ban.set_policy(self.store, {"unban": ["claude"]}, actor="sb-lead")
        self.assertTrue(barrier.agent_may("GET", "/api/provider-ban", project="chemistry"))
        self.assertFalse(barrier.agent_may("POST", "/api/provider-ban", project="chemistry"))
        self.assertFalse(barrier.agent_may("POST", "/api/provider-ban", project="switchboard"))

        # Owner CAN update policy explicitly (reversible by owner only)
        upd = provider_ban.set_policy(self.store, {"unban": ["claude"]}, actor="owner")
        self.assertEqual(upd["banned"], [])
        self.assertFalse(provider_ban.is_banned("claude", self.store))
        upd2 = provider_ban.set_policy(self.store, {"ban": ["anthropic"]}, actor="owner")
        self.assertEqual(upd2["banned"], ["claude"])

    def test_quota_and_spawner_hard_block_claude_while_preserving_antigravity_and_codex(self):
        # Wildcard "any" / "all" excludes claude automatically even when atlas has 100% headroom
        snap = self.gov.snapshot(self.hub, providers="any", now_s=self.now_s,
                                 usage_override=self.use, accounts_override=self.accts)
        self.assertEqual(snap["banned_providers"], ["claude"])
        self.assertEqual({a["name"] for a in snap["accounts"]}, {"agy-a", "oai"})
        self.assertEqual(snap["recommendation"]["best_account"], "agy-a")

        # Explicit claude in quota plan or lease -> PermissionError PROVIDER_BANNED
        for bad in ({"provider": "claude"}, {"providers": "antigravity,claude"}, {"providers": "anthropic"}):
            with self.assertRaises(PermissionError) as ctx:
                self.gov.plan(self.hub, tasks=2, now_s=self.now_s, usage_override=self.use, accounts_override=self.accts, **bad)
            self.assertIn("PROVIDER_BANNED", str(ctx.exception))
            with self.assertRaises(PermissionError) as ctx2:
                self.gov.lease(self.hub, count=1, now_s=self.now_s, usage_override=self.use, accounts_override=self.accts, **bad)
            self.assertIn("PROVIDER_BANNED", str(ctx2.exception))

        # Direct spawner low-level primitives refuse claude fail-closed
        with self.assertRaises(PermissionError):
            spawner.resolve_cli_bin("claude")
        with self.assertRaises(PermissionError):
            spawner._exec_cli_task("claude", "atlas", "hello")

        # sb spawn refuses explicit claude, mixed pool with claude, claude model, or claude in models map
        out_p = os.path.join(self.tmp.name, "out.txt")
        for bad_req in (
            {"project": "chemistry", "provider": "claude", "task": "hi", "out": out_p},
            {"project": "chemistry", "providers": "antigravity,claude", "task": "hi", "out": out_p},
            {"project": "chemistry", "providers": "anthropic", "task": "hi", "out": out_p},
            {"project": "chemistry", "provider": "antigravity", "model": "claude-opus-5-5", "task": "hi", "out": out_p},
            {"project": "chemistry", "provider": "antigravity", "models": {"claude": "sonnet"}, "task": "hi", "out": out_p},
        ):
            with self.assertRaises(PermissionError) as ctx:
                spawner.spawn_agent(
                    self.hub, bad_req, governor=self.gov,
                    runner_fn=lambda *a, **kw: (0, "ok", ""),
                    usage_override=self.use, accounts_override=self.accts,
                )
            self.assertIn("PROVIDER_BANNED", str(ctx.exception))

        # sb sweep refuses sweep-level claude AND per-task sneaky claude inside manifest/tasks
        mgr = spawner.SweepManager(governor=self.gov)
        with self.assertRaises(PermissionError):
            mgr.start(
                self.hub,
                {"project": "chemistry", "provider": "claude", "tasks": [{"id": "t1", "prompt": "hi"}]},
                usage_override=self.use, accounts_override=self.accts,
            )
        with self.assertRaises(PermissionError):
            mgr.start(
                self.hub,
                {
                    "project": "chemistry",
                    "provider": "antigravity",
                    "tasks": [
                        {"id": "t1", "prompt": "ok task"},
                        {"id": "t2", "prompt": "sneaky task", "providers": ["claude"]},
                    ],
                },
                usage_override=self.use, accounts_override=self.accts,
            )
        with self.assertRaises(PermissionError):
            mgr.start(
                self.hub,
                {
                    "project": "chemistry",
                    "provider": "antigravity",
                    "tasks": [{"id": "t1", "prompt": "sneaky model", "model": "sonnet"}],
                },
                usage_override=self.use, accounts_override=self.accts,
            )

        # Antigravity + Codex spawn via "any" succeeds cleanly and NEVER touches atlas (claude)
        seen = []
        res = spawner.spawn_agent(
            self.hub,
            {"project": "chemistry", "providers": "any", "task": "clean check", "out": out_p},
            governor=self.gov,
            runner_fn=lambda prov, acct, prompt, **kw: (seen.append((prov, acct)) or 0, "clean output\n", ""),
            usage_override=self.use, accounts_override=self.accts,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(seen, [("antigravity", "agy-a")])

    def test_hub_create_send_relaunch_dispatch_terminals_runner_memory_and_collapse(self):
        # create_agent refuses claude
        with self.assertRaises(PermissionError):
            self.hub.create_agent({"provider": "claude", "project": "chemistry", "title": "bad"})
        # dispatch refuses explicit claude or claude model
        with self.assertRaises(PermissionError):
            self.hub.dispatch({"project": "chemistry", "task": "fix it", "provider": "claude"})
        with self.assertRaises(PermissionError):
            self.hub.dispatch({"project": "chemistry", "task": "fix it", "model": "claude-opus-5-5"})

        # Pre-existing legacy claude agent in DB: send, start/launch_block, relaunch-on-claude, runner, helpers all blocked!
        self.store.add_agent({
            "id": "legacy-claude", "project": "chemistry", "title": "Legacy",
            "provider": "claude", "account": "atlas", "model": "claude-fable-5-2",
            "mode": "terminal", "session_id": "11111111-2222-3333-4444-555555555555",
            "cwd": self.tmp.name, "state": "idle",
        })
        with self.assertRaises(PermissionError) as ctx:
            self.hub.send({"to": "legacy-claude", "body": "do not send repo here", "from": "owner"})
        self.assertIn("PROVIDER_BANNED", str(ctx.exception))

        # terminals.launch_block refuses starting legacy claude agent
        block_why = self.hub.t.launch_block(self.store.agent("legacy-claude"))
        self.assertIsNotNone(block_why)
        self.assertIn("PROVIDER_BANNED", block_why)

        # relaunch staying on claude is blocked
        with self.assertRaises(PermissionError):
            self.hub.relaunch("legacy-claude", {"model": "sonnet"})

        # runner.turn_command & start_turn refuse claude
        with self.assertRaises(PermissionError):
            runner.turn_command(self.store.agent("legacy-claude"), "/tmp/p", True, store=self.store)
        with self.assertRaises(PermissionError):
            self.hub.r.start_turn(self.store.agent("legacy-claude"))

        # helpers.start refuses starting a claude helper from a legacy claude parent
        with self.assertRaises(PermissionError):
            helpers.start(self.hub, {"from": "legacy-claude", "task": "do work"})

        # memory._call skips claude writer completely and falls through to antigravity; _call_claude raises!
        with self.assertRaises(PermissionError):
            memory._call_claude(self.hub, {"provider": "claude", "account": "atlas"}, "sys", "prompt",
                                memory.settings(self.store), {})
        called = []
        with mock.patch.object(memory, "_call_claude", side_effect=AssertionError("claude must never be called")), \
                mock.patch.object(memory, "_call_antigravity", side_effect=lambda *a, **kw: (called.append("antigravity") or "ok")):
            out = memory._call(
                self.hub, {"provider": "antigravity", "account": "agy-a"}, "sys", "prompt",
                {**memory.settings(self.store), "writers": ["claude", "antigravity", "codex"]}, {},
            )
        self.assertEqual(out, "ok")
        self.assertEqual(called, ["antigravity"])

        # nodes.pick_account skips claude and falls back to antigravity (first in 3-floor FALLBACK); set_default_provider rejects claude
        with mock.patch.object(nodes.discovery, "accounts", return_value=self.accts):
            self.assertIsNone(nodes.pick_account(self.hub, "claude", "claude-opus-5-5", self.use))
            self.assertEqual(nodes.place(self.hub, "lead", "claude", "claude-opus-5-5", self.use)[0], "antigravity")
        with self.assertRaises(PermissionError):
            nodes.set_default_provider(self.hub, "claude")

        # collapse.wake_project_lead refuses explicit claude and spills archived claude snapshot to antigravity
        with self.assertRaises(PermissionError):
            collapse.wake_project_lead(
                self.hub, "chemistry", providers="claude", governor=self.gov,
                usage_override=self.use, accounts_override=self.accts,
            )

        # nlp_router & subagent_guard.gate_hub_spawn hard-block claude even for owner
        r_nlp = nlp_router.classify_spawn("design clean experiment", provider="claude", hub=self.hub)
        self.assertFalse(r_nlp["allow"])
        self.assertEqual(r_nlp["decision"], "BLOCK_BANNED_PROVIDER")
        with self.assertRaises(PermissionError):
            subagent_guard.gate_hub_spawn(
                self.hub, "chemistry", "design clean experiment",
                actor="owner", is_owner=True, provider="claude", kind="spawn",
            )

    def test_pretool_box_guard_blocks_shell_claude_and_anthropic_api_but_allows_safe_commands(self):
        blocked = [
            'claude -p "review repo"',
            'claude --version',
            '/usr/local/bin/claude "hello"',
            'HOME=/tmp claude',
            'npx @anthropic-ai/claude-code',
            'python3 -m anthropic',
            'curl -s https://api.anthropic.com/v1/messages -d "{}"',
            'python3 -c "import urllib.request; urllib.request.urlopen(\'https://api.anthropic.com/v1/messages\')"',
        ]
        for cmd in blocked:
            reason = provider_ban.check_tool(
                "run_command", {"CommandLine": cmd}, agent_id="demo-agent", state_dir=self.tmp.name,
            )
            self.assertIsNotNone(reason, f"expected hard-block for: {cmd}")
            self.assertIn("PROVIDER_BANNED", reason)

        allowed = [
            'grep -rn "claude" switchboard/',
            'git log -n 5 --grep="claude"',
            'echo "claude is banned from my network"',
            'python3 -m unittest tests.test_provider_ban',
            'sb provider-ban status',
            'cat README.md',
        ]
        for cmd in allowed:
            reason = provider_ban.check_tool(
                "run_command", {"CommandLine": cmd}, agent_id="demo-agent", state_dir=self.tmp.name,
            )
            self.assertIsNone(reason, f"expected safe command allowed: {cmd}")

        # End-to-end real bin/sb-pretool-guard CLI JSON contract (Antigravity payload)
        payload = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "claude -p 'read repo'"}},
            "cwd": self.tmp.name,
        })
        env = {**os.environ, "SB_STATE": self.tmp.name, "SB_AGENT": "demo-agent"}
        proc = subprocess.run([BOX_GUARD_BIN], input=payload, text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("PROVIDER_BANNED", out["reason"])

    def test_gemini_38_hard_banned_and_helium_cheap_default_supported(self):
        # Fail-closed default bans gemini-3.8* everywhere (helpers, create_agent, dispatch, spawner, shell hook)
        self.assertTrue(provider_ban.is_banned_model("gemini-3.8-flash-medium", self.store))
        self.assertTrue(provider_ban.is_banned_model("gemini-3.8-pro", self.store))
        self.assertFalse(provider_ban.is_banned_model("gemini-helium-medium", self.store))
        self.assertFalse(provider_ban.is_banned_model("gemini-helium-high", self.store))
        self.assertFalse(provider_ban.is_banned_model("gemini-4-neon-xhigh", self.store))

        with self.assertRaises(PermissionError) as ctx:
            self.hub.create_agent({
                "provider": "antigravity", "project": "chemistry", "title": "bad-38",
                "model": "gemini-3.8-flash-medium",
            })
        self.assertIn("MODEL_BANNED", str(ctx.exception))

        with self.assertRaises(PermissionError) as ctx2:
            self.hub.dispatch({"project": "chemistry", "task": "check", "model": "gemini-3.8-flash-medium"})
        self.assertIn("MODEL_BANNED", str(ctx2.exception))

        # Helpers under a Neon-XHigh parent default to gemini-helium-medium, accept all Helium tiers, reject 3.8
        self.store.add_agent({
            "id": "neon-lead", "project": "chemistry", "title": "Neon Lead",
            "provider": "antigravity", "account": "agy-a", "model": "gemini-4-neon-xhigh",
            "mode": "terminal", "cwd": self.tmp.name, "state": "idle",
        })
        parent = self.store.agent("neon-lead")
        self.assertEqual(helpers.smaller_model(parent), "gemini-helium-medium")
        for slug in ("gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh"):
            self.assertEqual(helpers.smaller_model(parent, slug), slug)
        with self.assertRaises(PermissionError) as ctx3:
            helpers.start(self.hub, {"from": "neon-lead", "task": "audit", "model": "gemini-3.8-flash-medium"})
        self.assertIn("MODEL_BANNED", str(ctx3.exception))

        # Nodes 3-floor antigravity models & memory antigravity writer never use 3.8; memory writer stays Helium
        self.assertEqual(nodes.PROVIDERS["antigravity"]["models"]["lead"], "gemini-4-neon-xhigh")
        self.assertEqual(nodes.PROVIDERS["antigravity"]["models"]["middle"], "gemini-4-carbon-high")
        self.assertEqual(nodes._model_word("gemini-helium-high"), "Helium")
        self.assertEqual(memory.DEFAULTS["writer_models"]["antigravity"], "gemini-helium-medium")

        # PreToolUse hook blocks direct shell agy --model gemini-3.8* while allowing Helium & safe commands
        deny = provider_ban.check_tool(
            "run_command", {"CommandLine": "agy --model gemini-3.8-flash-medium -p hi"},
            agent_id="demo-agent", state_dir=self.tmp.name,
        )
        self.assertIsNotNone(deny)
        self.assertIn("MODEL_BANNED", deny)
        self.assertIsNone(provider_ban.check_tool(
            "run_command", {"CommandLine": "agy --model gemini-helium-high -p hi"},
            agent_id="demo-agent", state_dir=self.tmp.name,
        ))


if __name__ == "__main__":
    unittest.main()
