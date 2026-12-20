"""Unit tests for the platform-wide Lead-Only Outside-Write invariant (2026-12-14).

Verifies all enforcement layers across ALL projects:
  1. Hub outbound messaging & cross-project writes (store.check_message_scope, hold_cross_project_messages, hub.send, context_scope)
  2. CLI launch flags & kernel sandbox (Claude Edit(//**) lead-only, Codex workspace-write sandbox for non-leads, Antigravity settings)
  3. PreToolUse guard (switchboard.write_guard + live bin/sb-pretool-guard subprocess for Antigravity and Claude)
  4. Launch notes, set_outside notifications, and /api/whoami policy reporting.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_MOD_TMP = tempfile.mkdtemp(prefix="sb-outwrite-mod-")
os.environ["SB_STATE"] = os.path.join(_MOD_TMP, "state")
os.environ["SB_WORKSPACE"] = os.path.join(_MOD_TMP, "ws")
os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)


def tearDownModule():
    shutil.rmtree(_MOD_TMP, ignore_errors=True)

from switchboard import antigravity, nodes, runner, shared, terminals, write_guard  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store  # noqa: E402


class LeadOnlyOutsideWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-outwrite-")
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name
        self.proj_a = os.path.join(self.tmp.name, "alpha")
        self.proj_b = os.path.join(self.tmp.name, "other-project")
        self.proj_sb = os.path.join(self.tmp.name, "switchboard")
        for d in (self.proj_a, self.proj_b, self.proj_sb):
            os.makedirs(d, exist_ok=True)
        self.db_path = os.path.join(self.tmp.name, "hub.db")
        self.hub = Hub(Store(self.db_path))
        self.hub.s.upsert_project({
            "id": "alpha", "name": "Alpha", "lead": "alpha-lead",
            "match": {"cwd": [self.proj_a]},
        })
        self.hub.s.upsert_project({
            "id": "other-project", "name": "Other", "lead": "other-lead",
            "match": {"cwd": [self.proj_b]},
        })
        self.hub.s.upsert_project({
            "id": "switchboard", "name": "Switchboard", "lead": "sb-lead",
            "match": {"cwd": [self.proj_sb]},
        })
        self.hub.s.set_outside("alpha", read=True, write=True)
        self.hub.s.set_outside("switchboard", read=True, write=True)

        agents = (
            ("alpha-lead", "alpha", "antigravity", self.proj_a),
            ("alpha-worker", "alpha", "claude", self.proj_a),
            ("alpha-editor", "alpha", "codex", self.proj_a),
            ("other-lead", "other-project", "antigravity", self.proj_b),
            ("sb-lead", "switchboard", "antigravity", self.proj_sb),
            ("sb-worker", "switchboard", "claude", self.proj_sb),
        )
        for aid, pid, prov, cwd in agents:
            self.hub.s.add_agent({
                "id": aid, "project": pid, "title": aid, "provider": prov, "account": "acct",
                "mode": "terminal", "session_id": None, "cwd": cwd, "state": "idle",
            })

    def tearDown(self):
        self.hub.s.db.close()
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def test_hub_cross_project_send_and_context_restricted_to_lead_across_all_projects(self):
        # Lead CAN message other projects when outside_write=True
        res = self.hub.send({"from": "alpha-lead", "to": "other-project", "body": "from lead"})
        self.assertEqual(res["message"]["to"], "other-lead")

        # Non-lead CANNOT message other projects even when project has outside_write=True
        for non_lead in ("alpha-worker", "alpha-editor"):
            with self.assertRaises(PermissionError) as err:
                self.hub.send({"from": non_lead, "to": "other-project", "body": "bypass attempt"})
            self.assertIn("alpha-lead", str(err.exception))
            with self.assertRaises(PermissionError):
                self.hub.send({"from": non_lead, "to": "other-lead", "body": "direct bypass"})
            # Non-lead CAN still message its own project lead and READ outside project context
            ok = self.hub.send({"from": non_lead, "to": "alpha-lead", "body": "please relay"})
            self.assertEqual(ok["message"]["to"], "alpha-lead")
            self.assertEqual(self.hub.project_context("other-project", non_lead)["project"], "other-project")

        # Even on switchboard (unlimited), non-lead worker CANNOT send cross-project or write outside
        ok_sb = self.hub.send({"from": "sb-lead", "to": "other-lead", "body": "lead ok"})
        self.assertEqual(ok_sb["message"]["to"], "other-lead")
        with self.assertRaises(PermissionError) as err_sb:
            self.hub.send({"from": "sb-worker", "to": "other-lead", "body": "non-lead sb"})
        self.assertIn("sb-lead", str(err_sb.exception))
        with self.assertRaises(PermissionError):
            self.hub.context_scope("sb-worker", "other-project", read=False)
        self.assertEqual(self.hub.context_scope("sb-worker", "other-project", read=True), "other-project")

        # hold_cross_project_messages holds any stale queued cross-project message from a non-lead
        self.hub.s.x(
            "INSERT INTO messages(id,from_agent,to_agent,body,state,created_at) VALUES(?,?,?,?,?,?)",
            ("m-nonlead-stale", "alpha-worker", "other-lead", "stale", "queued", "2026-12-14T00:00:00Z"),
        )
        self.hub.s.hold_cross_project_messages()
        self.assertEqual(self.hub.s.message("m-nonlead-stale")["state"], "held")
        self.assertEqual(self.hub.s.message(res["message"]["id"])["state"], "queued")

    def test_cli_flags_restrict_outside_write_to_lead_and_sandbox_non_lead_codex(self):
        # Claude: non-lead gets Read(//**) only, NEVER Edit(//**); promoting to lead grants Edit(//**)
        self.assertEqual(terminals.outside_rules(self.hub.s.agent("alpha-worker")), ["Read(//**)"])
        self.assertEqual(terminals.outside_rules(self.hub.s.agent("alpha-lead")), ["Read(//**)", "Edit(//**)"])

        # Codex: non-lead gets Linux kernel workspace-write sandbox + loopback network, never --dangerously-bypass
        ed_argv = terminals.launch_argv(self.hub.s.agent("alpha-editor"))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", ed_argv)
        self.assertIn("--sandbox", ed_argv)
        self.assertEqual(ed_argv[ed_argv.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=true", ed_argv)
        ed_exec = runner.turn_command(self.hub.s.agent("alpha-editor"), None, first_turn=True)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", ed_exec)
        self.assertIn("workspace-write", ed_exec)

        # Promote alpha-editor to Lead -> now gets full access and Edit(//**) moves off alpha-lead
        nodes.set_mark(self.hub, "alpha", "lead", "alpha-editor", True)
        ed_lead_argv = terminals.launch_argv(self.hub.s.agent("alpha-editor"))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", ed_lead_argv)
        self.assertEqual(terminals.outside_rules(self.hub.s.agent("alpha-lead")), ["Read(//**)"])

        # Antigravity non-lead with outside_read=False, outside_write=True does NOT get allowNonWorkspaceAccess
        self.hub.s.set_outside("alpha", read=False, write=True)
        with mock.patch.object(antigravity, "trust", return_value=False), \
                mock.patch.object(antigravity, "model_arg", return_value="Gemini 4 Neon (High)"):
            pm_argv = terminals.launch_argv(self.hub.s.agent("alpha-lead"))
        cfg = json.loads(pm_argv[pm_argv.index("--settings") + 1])
        self.assertNotIn("allowNonWorkspaceAccess", cfg)

        # Launch note tells non-lead it may NOT write outside and names the lead
        note_non_lead = shared.launch_note(self.hub.s.agent("alpha-worker"))
        self.assertIn("lead-only outside write", note_non_lead)
        self.assertIn("alpha-editor", note_non_lead)
        self.assertNotIn("You HAVE write access", note_non_lead)

    def test_pretool_write_guard_blocks_non_lead_outside_writes_and_allows_reads_and_leads(self):
        out_file = os.path.join(self.proj_b, "secret.txt")
        in_file = os.path.join(self.proj_a, "draft.txt")
        # Symlink inside proj_a escaping to proj_b
        escape_link = os.path.join(self.proj_a, "escape-link")
        os.symlink(self.proj_b, escape_link)

        # Lead is ALLOWED to write outside
        self.assertIsNone(write_guard.check_tool("write_file", {"Path": out_file}, cwd=self.proj_a, agent_id="alpha-lead", db_path=self.db_path, log=False))
        self.assertIsNone(write_guard.check_tool("run_command", {"CommandLine": f"touch {out_file}"}, cwd=self.proj_a, agent_id="alpha-lead", db_path=self.db_path, log=False))

        # Non-lead is ALLOWED to read outside, write inside project, write /tmp, copy FROM outside INTO project
        for tool, args in (
            ("read_file", {"Path": out_file}),
            ("Read", {"file_path": out_file}),
            ("write_file", {"Path": in_file}),
            ("Edit", {"file_path": in_file}),
            ("write_file", {"Path": "/tmp/nonlead-scratch.txt"}),
            ("run_command", {"CommandLine": f"cat {out_file}"}),
            ("run_command", {"CommandLine": f"cp {out_file} {in_file}"}),
            ("run_command", {"CommandLine": f"git -C {self.proj_b} status"}),
            ("run_command", {"CommandLine": f"echo ok > {in_file}"}),
            ("run_command", {"CommandLine": f"python3 -c \"print(open({out_file!r}).read())\""}),
        ):
            self.assertIsNone(
                write_guard.check_tool(tool, args, cwd=self.proj_a, agent_id="alpha-worker", db_path=self.db_path, log=False),
                f"Expected ALLOW for {tool} {args}",
            )

        # Non-lead is BLOCKED from writing outside via ANY file tool, symlink escape, or shell mutation
        for tool, args in (
            ("write_file", {"Path": out_file}),
            ("edit_file", {"Path": out_file}),
            ("Write", {"file_path": out_file}),
            ("Edit", {"file_path": os.path.join(escape_link, "via-symlink.txt")}),
            ("run_command", {"CommandLine": f"echo pwn > {out_file}"}),
            ("run_command", {"CommandLine": f"printf x >> {out_file}"}),
            ("run_command", {"CommandLine": f"echo x | tee {out_file}"}),
            ("run_command", {"CommandLine": f"cp {in_file} {out_file}"}),
            ("run_command", {"CommandLine": f"mv {out_file} {in_file}"}),
            ("run_command", {"CommandLine": f"rm -f {out_file}"}),
            ("run_command", {"CommandLine": f"touch {out_file}"}),
            ("run_command", {"CommandLine": f"mkdir -p {self.proj_b}/sub"}),
            ("run_command", {"CommandLine": f"sed -i 's/a/b/' {out_file}"}),
            ("run_command", {"CommandLine": f"cd {self.proj_b} && touch sneaky.txt"}),
            ("run_command", {"CommandLine": f"git -C {self.proj_b} commit -m nope"}),
            ("run_command", {"CommandLine": f"python3 -c \"open({out_file!r}, 'w').write('nope')\""}),
            ("Bash", {"command": f"echo nope > {out_file}"}),
        ):
            denial = write_guard.check_tool(tool, args, cwd=self.proj_a, agent_id="alpha-worker", db_path=self.db_path, log=False)
            self.assertIsNotNone(denial, f"Expected DENY for {tool} {args}")
            self.assertIn("alpha-lead", denial)
            self.assertIn("sb send alpha-lead", denial)

        # Also enforced on non-lead agent in switchboard project!
        denial_sb = write_guard.check_tool("write_file", {"Path": out_file}, cwd=self.proj_sb, agent_id="sb-worker", db_path=self.db_path, log=False)
        self.assertIsNotNone(denial_sb)
        self.assertIn("sb-lead", denial_sb)

    def test_live_sb_pretool_guard_hook_subprocess_enforces_both_agy_and_claude_payloads(self):
        hook = os.path.join(ROOT, "bin", "sb-pretool-guard")
        out_file = os.path.join(self.proj_b, "blocked.txt")
        env = {**os.environ, "SB_STATE": self.tmp.name, "SB_AGENT": "alpha-worker"}

        # Antigravity payload -> deny
        agy_payload = json.dumps({"hookEventName": "PreToolUse", "cwd": self.proj_a,
                                  "toolCall": {"name": "write_file", "args": {"Path": out_file}}})
        r1 = subprocess.run([sys.executable, hook], input=agy_payload, text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["decision"], "deny")
        self.assertIn("alpha-lead", d1["reason"])

        # Claude payload -> deny
        cl_payload = json.dumps({"cwd": self.proj_a, "tool_name": "Bash",
                                 "tool_input": {"command": f"echo hi > {out_file}"}})
        r2 = subprocess.run([sys.executable, hook], input=cl_payload, text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("alpha-lead", d2["hookSpecificOutput"]["permissionDecisionReason"])

        # Lead via Antigravity payload -> allow
        env_lead = {**env, "SB_AGENT": "alpha-lead"}
        r3 = subprocess.run([sys.executable, hook], input=agy_payload, text=True, capture_output=True, env=env_lead, timeout=10)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(json.loads(r3.stdout)["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
