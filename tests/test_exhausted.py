"""Out-of-tokens and out-of-context detection, ping refusal, delivery hold, confirm failure, and auto-recovery."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SB_STATE"] = tempfile.mkdtemp(prefix="sbexh-")

from switchboard import autoclear, discovery, exhausted, fleet, handoff, inbox, stuck  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, iso_from_epoch  # noqa: E402


AGY_INDIVIDUAL_QUOTA = """> [from fleet-managr-2 via sb] [G4-3 RUNNING] job 1371

⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 136h12m27s.
Error ID: 3af58824-eede-4a8a-ae2b-1cadb5b171cd-1992
────────────────────────────────────────────────────────────
>
"""

AGY_429 = """> go

⚠ RESOURCE_EXHAUSTED (code 429): quota reached. Resets in 2h3m.

>
"""

AGY_TOO_BIG = """> continue

⚠ INVALID_ARGUMENT (code 400): The request could not be processed by the model. Please retry; if the error persists, reduce the size of the prompt or conversation history.

>
"""

CODEX_LIMIT_SCREEN = """› [from lead-agent via sb] CRITICAL NOTE
■ You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 3rd, 2026 12:45 PM.
  ← for agents · ? for shortcuts
"""


class FakeTerm:
    def __init__(self, screen="", alive=True, busy=False, ready=True, comp="", still=60.0, last_output=None, started_at=None, aid="test"):
        self.aid = aid
        self.screen = screen
        self.alive = alive
        self.busy = busy
        self.ready = ready
        self.comp = comp
        self.still = still
        self.last_output = time.time() - 60 if last_output is None else last_output
        self.state = {"started_at": time.time() - 300 if started_at is None else started_at}
        self.typed = []
        self.listeners = set()
        self.last_viewed = 0.0

    def view(self):
        return self.ready, self.busy, self.comp

    def dialog(self):
        return None

    def background(self):
        return False

    def steady_for(self):
        return self.still

    def text(self):
        return self.screen

    def write(self, data):
        self.typed.append(data)


def _write_jsonl(rows):
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return path


class ExhaustedUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbexh-case-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        exhausted._tx_cache.clear()

    def test_screen_patterns_agy_and_codex(self):
        sc = exhausted.screen_exhaustion(AGY_INDIVIDUAL_QUOTA, "antigravity", last_output=1_700_000_000)
        self.assertIsNotNone(sc)
        self.assertEqual(sc["kind"], "out_of_tokens")
        self.assertIn("Individual quota reached", sc["reason"])
        self.assertIsNotNone(sc["resets"])

        sc429 = exhausted.screen_exhaustion(AGY_429, "antigravity", last_output=1_700_000_000)
        self.assertEqual(sc429["kind"], "out_of_tokens")

        sctx = exhausted.screen_exhaustion(AGY_TOO_BIG, "antigravity", last_output=1_700_000_000)
        self.assertEqual(sctx["kind"], "out_of_context")

        scodex = exhausted.screen_exhaustion(CODEX_LIMIT_SCREEN, "codex", last_output=1_700_000_000)
        self.assertEqual(scodex["kind"], "out_of_tokens")
        self.assertIn("usage limit", scodex["reason"].lower())

        # stuck.read ignores new Individual quota reached screen just like 429
        self.assertIsNone(stuck.read(AGY_INDIVIDUAL_QUOTA))

    def test_claude_transcript_prompt_too_long_and_recovery(self):
        ts = "2026-11-30T01:30:12Z"
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-11-30T01:30:11Z", "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "timestamp": ts, "error": "invalid_request", "isApiErrorMessage": True,
             "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "Prompt is too long"}]}},
        ])
        tx = exhausted.transcript_exhaustion(p, "claude")
        self.assertIsNotNone(tx)
        self.assertEqual(tx["kind"], "out_of_context")
        self.assertIn("Prompt is too long", tx["reason"])

        # Appending a real assistant reply clears it
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant", "timestamp": "2026-11-30T01:31:00Z",
                "message": {"model": "claude-fable-5-2", "role": "assistant", "content": [{"type": "text", "text": "ok"}]}
            }) + "\n")
        self.assertIsNone(exhausted.transcript_exhaustion(p, "claude"))

    def test_codex_transcript_usage_limit_and_recovery(self):
        p = _write_jsonl([
            {"type": "event_msg", "timestamp": "2026-11-30T00:06:53Z", "payload": {
                "type": "task_complete", "last_agent_message": None,
                "error": {"message": "You’ve hit your usage limit. Try again later.", "codex_error_info": "usage_limit_exceeded"},
            }},
        ])
        tx = exhausted.transcript_exhaustion(p, "codex")
        self.assertIsNotNone(tx)
        self.assertEqual(tx["kind"], "out_of_tokens")
        self.assertIn("usage limit", tx["reason"].lower())

        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "response_item", "timestamp": "2026-11-30T00:10:00Z",
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "back!"}]},
            }) + "\n")
        self.assertIsNone(exhausted.transcript_exhaustion(p, "codex"))

    def test_account_exhaustion_respects_handoff_room(self):
        now_s = time.time()
        future = iso_from_epoch(now_s + 3600)
        read_at = iso_from_epoch(now_s)
        accts = [
            {"name": "ag1", "kind": "antigravity"},
            {"name": "ag2", "kind": "antigravity"},
            {"name": "oai", "kind": "codex"},
        ]
        # When ag2 has room (50% < 95%), ag1 at 100% is NOT blocked because handoff can move it
        use_room = {
            "ag1": {"read_at": read_at, "stale": False, "error": None,
                    "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}]},
            "ag2": {"read_at": read_at, "stale": False, "error": None,
                    "limits": [{"key": "weekly", "label": "Weekly", "used": 50, "resets": future}]},
            "oai": {"read_at": read_at, "stale": False, "error": None,
                    "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}]},
        }
        ag_agent = {"id": "a1", "provider": "antigravity", "account": "ag1", "model": "gemini-4-neon-high"}
        codex_agent = {"id": "c1", "provider": "codex", "account": "oai", "model": "gpt-6.2-astra"}
        with mock.patch.object(discovery, "accounts", return_value=accts):
            self.assertIsNone(exhausted.account_exhaustion(self.store, ag_agent, use=use_room, now=now_s))
            # Codex oai has no fallback account -> out_of_tokens
            c_ex = exhausted.account_exhaustion(self.store, codex_agent, use=use_room, now=now_s)
            self.assertIsNotNone(c_ex)
            self.assertEqual(c_ex["kind"], "out_of_tokens")

            # Under graceful drain-to-zero (default at=100), ag2 at 97% (3% left) still serves as fallback for ag1!
            use_drain = dict(use_room, ag2={"read_at": read_at, "stale": False, "error": None,
                                            "limits": [{"key": "weekly", "label": "Weekly", "used": 97, "resets": future}]})
            self.assertIsNone(exhausted.account_exhaustion(self.store, ag_agent, use=use_drain, now=now_s))
            ag2_agent = {"id": "a2", "provider": "antigravity", "account": "ag2", "model": "gemini-4-neon-high"}
            self.assertIsNone(exhausted.account_exhaustion(self.store, ag2_agent, use=use_drain, now=now_s))
            # Only when ag2 ALSO hits 100% does ag1 have no fallback -> out_of_tokens
            use_full = dict(use_room, ag2={"read_at": read_at, "stale": False, "error": None,
                                           "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}]})
            a1_ex = exhausted.account_exhaustion(self.store, ag_agent, use=use_full, now=now_s)
            self.assertIsNotNone(a1_ex)
            self.assertEqual(a1_ex["kind"], "out_of_tokens")

    def test_handoff_limit_hit_catches_individual_quota_reached(self):
        h = Hub(self.store)
        t = FakeTerm(screen=AGY_INDIVIDUAL_QUOTA)
        ag = {"id": "a24", "provider": "antigravity", "account": "ag1"}
        hit = h.handoff.limit_hit(ag, t)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "quota")
        self.assertIn("Individual quota reached", hit["text"])

    def test_antigravity_does_not_false_out_of_context_on_token_count(self):
        # Healthy agy Neon sessions routinely run past 512k and auto-compact on the next turn;
        # ct >= cw alone must not synthetically block agy, whereas an actual screen error still must.
        h = Hub(self.store)
        ag = {
            "id": "ag-neon", "provider": "antigravity", "account": "ag1", "model": "gemini-4-neon-high",
            "context_tokens": 520_000, "context_window": 512_000, "last_activity": iso_from_epoch(time.time()),
        }
        h.t.terms["ag-neon"] = FakeTerm(screen="> ", aid="ag-neon")
        with mock.patch.object(discovery, "accounts", return_value=[{"name": "ag1", "kind": "antigravity"}]):
            self.assertIsNone(exhausted.status(h, ag, use={}))
            h.t.terms["ag-neon"] = FakeTerm(screen=AGY_TOO_BIG, aid="ag-neon")
            ex = exhausted.status(h, ag, use={})
            self.assertIsNotNone(ex)
            self.assertEqual(ex["kind"], "out_of_context")
            self.assertEqual(ex["source"], "screen_context")

        # Non-antigravity providers (Claude/Codex) still fall back to out_of_context at ct >= cw.
        cl = {
            "id": "cl-full", "provider": "claude", "account": "atlas", "model": "claude-opus-5-5",
            "context_tokens": 200_000, "context_window": 200_000, "last_activity": iso_from_epoch(time.time()),
        }
        h.t.terms["cl-full"] = FakeTerm(screen="❯ ", aid="cl-full")
        with mock.patch.object(discovery, "accounts", return_value=[{"name": "atlas", "kind": "claude"}]):
            ex_cl = exhausted.status(h, cl, use={})
            self.assertIsNotNone(ex_cl)
            self.assertEqual(ex_cl["kind"], "out_of_context")
            self.assertEqual(ex_cl["source"], "context_window")


class ExhaustedHubFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbexh-hub-")
        self.store = Store(os.path.join(self.tmp, "hub.db"))
        self.hub = Hub(self.store)
        from switchboard import provider_ban
        assert provider_ban.is_banned("claude", self.store)
        provider_ban.set_policy(self.store, {"banned": []}, actor="owner")
        exhausted._tx_cache.clear()
        self.store.upsert_project({"id": "demo", "name": "Demo"})
        self.store.add_agent({"id": "sender", "project": "demo", "title": "Sender",
                              "provider": "claude", "account": "atlas", "model": "claude-opus-5-5", "mode": "terminal"})
        self.store.add_agent({"id": "healthy", "project": "demo", "title": "Healthy",
                              "provider": "claude", "account": "atlas", "model": "claude-fable-5-2", "mode": "terminal"})
        self.store.add_agent({"id": "dead-codex", "project": "demo", "title": "Worker-C",
                              "provider": "codex", "account": "oai", "model": "gpt-6.2-astra", "mode": "terminal"})
        self.store.add_agent({"id": "full-claude", "project": "demo", "title": "Persona",
                              "provider": "claude", "account": "atlas", "model": "claude-fable-5-2",
                              "mode": "terminal", "session_id": "sid-full"})

    def _usage(self):
        now_s = time.time()
        future = iso_from_epoch(now_s + 7200)
        read_at = iso_from_epoch(now_s)
        return {
            "atlas": {"read_at": read_at, "stale": False, "error": None,
                      "limits": [{"key": "weekly", "label": "Weekly", "used": 35, "resets": future}]},
            "oai": {"read_at": read_at, "stale": False, "error": None,
                    "limits": [{"key": "weekly", "label": "Weekly", "used": 100, "resets": future}]},
        }

    def test_hub_send_refuses_agent_ping_allows_owner_and_slash(self):
        accts = [{"name": "atlas", "kind": "claude"}, {"name": "oai", "kind": "codex"}]
        use = self._usage()
        full_tx = _write_jsonl([
            {"type": "assistant", "timestamp": "2026-11-30T01:30:12Z", "error": "invalid_request",
             "isApiErrorMessage": True,
             "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "Prompt is too long"}]}},
        ])
        self.hub.handoff.set_usage(use)
        with mock.patch.object(discovery, "accounts", return_value=accts), \
                mock.patch.object(discovery, "transcript_path",
                                  side_effect=lambda prov, sid, acct=None: full_tx if sid == "sid-full" else None):
            # Agent -> out_of_tokens agent is refused with clear message naming healthy peer
            with self.assertRaises(ValueError) as ctx:
                self.hub.send({"to": "dead-codex", "from": "sender", "body": "please run eval"})
            self.assertIn("out of tokens", str(ctx.exception))
            self.assertIn("healthy", str(ctx.exception))

            # Agent -> out_of_context agent is refused
            with self.assertRaises(ValueError) as ctx2:
                self.hub.send({"to": "full-claude", "from": "sender", "body": "please review"})
            self.assertIn("out of context", str(ctx2.exception))
            self.assertIn("Prompt is too long", str(ctx2.exception))

            # Agent -> healthy agent succeeds
            res_ok = self.hub.send({"to": "healthy", "from": "sender", "body": "hi"})
            self.assertEqual(res_ok["message"]["state"], "queued")
            self.assertNotIn("warning", res_ok)

            # Owner -> exhausted agent is allowed with a warning; recovery slash command gets no warning
            res_own = self.hub.send({"to": "dead-codex", "from": "owner", "body": "for when quota returns"})
            self.assertEqual(res_own["message"]["state"], "queued")
            self.assertIn("out of tokens", res_own["warning"])

            res_slash = self.hub.send({"to": "full-claude", "from": "owner", "body": "/clear"})
            self.assertEqual(res_slash["message"]["state"], "queued")
            self.assertNotIn("warning", res_slash)

            # agent_view and project_context both expose exhausted state
            v = self.hub.agent_view(self.store.agent("dead-codex"), use=use)
            self.assertEqual(v["exhausted"]["kind"], "out_of_tokens")
            pc = self.hub.project_context("demo", viewer="sender")
            by_id = {a["id"]: a for a in pc["agents"]}
            self.assertEqual(by_id["dead-codex"]["exhausted"]["kind"], "out_of_tokens")
            self.assertEqual(by_id["full-claude"]["exhausted"]["kind"], "out_of_context")
            self.assertIsNone(by_id["healthy"]["exhausted"])

    def test_inbox_lead_target_falls_back_when_lead_exhausted(self):
        self.store.upsert_project({"id": "demo", "name": "Demo", "lead": "dead-codex"})
        accts = [{"name": "atlas", "kind": "claude"}, {"name": "oai", "kind": "codex"}]
        self.hub.handoff.set_usage(self._usage())
        with mock.patch.object(discovery, "accounts", return_value=accts):
            self.assertIsNone(inbox.lead_target(self.hub, "sender", "demo"))
            self.store.upsert_project({"id": "demo", "name": "Demo", "lead": "healthy"})
            self.assertEqual(inbox.lead_target(self.hub, "sender", "demo"), "healthy")

    def test_confirm_fails_delivered_message_on_prompt_too_long_and_unblocks_autoclear(self):
        now_iso = iso_from_epoch(time.time())
        full_tx = _write_jsonl([
            {"type": "user", "timestamp": now_iso, "message": {"role": "user", "content": "ping"}},
            {"type": "assistant", "timestamp": now_iso, "error": "invalid_request", "isApiErrorMessage": True,
             "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "Prompt is too long"}]}},
        ])
        m, _ = self.store.enqueue("full-claude", "ping", frm="sender")
        self.store.x("UPDATE messages SET state='delivered', turn_id=?, delivered_at=? WHERE id=?",
                     ("pty-" + m["id"], now_iso, m["id"]))
        ft = FakeTerm(screen="❯ ", still=30.0)
        self.hub.t.terms["full-claude"] = ft
        with mock.patch.object(discovery, "transcript_path", return_value=full_tx):
            self.hub.t._confirm_one(self.store.message(m["id"]))
            m2 = self.store.message(m["id"])
            self.assertEqual(m2["state"], "failed")
            self.assertIn("out of context", m2["error"])
            self.assertIn("Prompt is too long", m2["error"])

            # Now no delivered messages block autoclear; autoclear triggers even with context_tokens=0
            autoclear.check(self.hub.t, self.store.agent("full-claude"), ft)
            self.assertEqual(ft.typed, ["/clear", "\r"])

    def test_delivery_tick_holds_queued_messages_for_exhausted_agent_but_allows_slash(self):
        accts = [{"name": "atlas", "kind": "claude"}, {"name": "oai", "kind": "codex"}]
        ft = FakeTerm(screen="› ", still=30.0, aid="dead-codex")
        self.hub.t.terms["dead-codex"] = ft
        m, _ = self.store.enqueue("dead-codex", "do work", frm="owner")
        with mock.patch.object(discovery, "accounts", return_value=accts):
            self.hub.handoff.set_usage(self._usage())
            self.hub.t.tick()
            m2 = self.store.message(m["id"])
            self.assertEqual(m2["state"], "queued")
            self.assertIn("out of tokens", m2["error"] or "")
            self.assertEqual(ft.typed, [])
            # Recovery slash command (/clear) bypasses the hold so the owner can recover out-of-context agents
            self.store.x("DELETE FROM messages WHERE id=?", (m["id"],))
            ms, _ = self.store.enqueue("dead-codex", "/clear", frm="owner")
            self.hub.t.tick()
            self.assertEqual(self.store.message(ms["id"])["state"], "delivering")
            self.assertTrue(any("/clear" in chunk for chunk in ft.typed))

    def test_work_nudge_skips_exhausted_agents(self):
        accts = [{"name": "atlas", "kind": "claude"}, {"name": "oai", "kind": "codex"}]
        old = iso_from_epoch(time.time() - 5 * 86400)
        self.store.x("INSERT INTO work(project,title,status,priority,agent,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                     ("demo", "stale task", "doing", 2, "dead-codex", old, old))
        self.store.x("INSERT INTO work(project,title,status,priority,agent,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                     ("demo", "stale healthy", "doing", 2, "healthy", old, old))
        self.hub.handoff.set_usage(self._usage())
        with mock.patch.object(discovery, "accounts", return_value=accts):
            asked = fleet.work_nudge(self.hub, running=lambda aid: True)
            self.assertNotIn("dead-codex", asked)
            self.assertIn("healthy", asked)


if __name__ == "__main__":
    unittest.main()
