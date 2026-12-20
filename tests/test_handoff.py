"""Account handoff: the usage-limit notice is recognised, the right account is picked (Fable weekly only for Fable,
the reserve only when nothing else has room, stale readings never), an agent stopped on a limit moves and is told to continue exactly once, an agent
near its limit moves at its next turn boundary (idle, before a message is typed, before a launch).
Run: python3 -m unittest tests.test_handoff
"""
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbhand-")
os.environ.setdefault("SB_STATE", os.path.join(TMP, "state"))
os.environ.setdefault("SB_WORKSPACE", os.path.join(TMP, "ws"))
os.environ.setdefault("SB_CLAUDE_BIN", os.path.join(HERE, "fake_cli.py"))
os.environ.setdefault("FAKE_PROJECTS", os.path.join(TMP, "projects"))
os.environ.setdefault("FAKE_CLI_LOG", os.path.join(TMP, "cli.jsonl"))
os.environ.setdefault("FAKE_BUSY_S", "0.5")

from switchboard import discovery, handoff, provider_ban, transcript  # noqa: E402
from switchboard import config  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store  # noqa: E402

discovery.CLAUDE_PROJECTS = os.environ["FAKE_PROJECTS"]  # same as other test modules when run together
PLANS = os.path.join(TMP, "plans.json")
json.dump({"accounts": [{"name": n, "kind": "claude", "config_dir": os.path.join(TMP, "cfg-" + n)} for n in ("one", "two", "spare")]},
          open(PLANS, "w"))
CFG = {"enabled": True, "at": 95, "reserve": ["spare"]}


class PlansMixin:
    """Swap in this file's accounts only while its tests run (other test modules have their own)."""
    def setUp(self):
        self._plans = config.PATH
        config.PATH = PLANS
        super().setUp()

    def tearDown(self):
        super().tearDown()
        config.PATH = self._plans


def ts(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t or time.time()))


def acct(*limits, stale=False):
    return {"limits": [{"key": k, "used": u} for k, u in limits], "read_at": "2026-11-01T00:00:00Z", "stale": stale,
            "error": None}


def limit_line(kind="seven_day", t=None):
    return {"type": "assistant", "uuid": f"u-{time.time()}", "timestamp": ts(t), "apiError": "usage_limit_reached",
            "apiErrorParams": {"rate_limit_info": {"rateLimitType": kind}},
            "message": {"model": "<synthetic>", "role": "assistant",
                        "content": [{"type": "text", "text": "You've hit your weekly limit · resets Nov 4"}]}}


def wait_for(fn, timeout=30.0, step=0.3):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def launches():
    try:
        with open(os.environ["FAKE_CLI_LOG"]) as f:
            return [json.loads(l) for l in f]
    except OSError:
        return []


class DetectAndPickTests(PlansMixin, unittest.TestCase):
    def test_limit_notice_is_the_last_word(self):
        p = os.path.join(TMP, "t.jsonl")
        rows = [{"type": "user", "timestamp": ts(), "message": {"role": "user", "content": "do it"}},
                {"type": "assistant", "timestamp": ts(), "message": {"model": "claude-opus-5-5", "content": [
                    {"type": "text", "text": "working"}]}},
                limit_line()]
        with open(p, "w") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        hit = transcript.limit_hit(p)
        self.assertEqual((hit["kind"], hit["text"][:20]), ("seven_day", "You've hit your week"))
        with open(p, "a") as f:  # a later synthetic note and a meta line do not hide it
            f.write(json.dumps({"type": "assistant", "timestamp": ts(), "message": {
                "model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}}) + "\n")
            f.write(json.dumps({"type": "user", "isMeta": True, "timestamp": ts(), "message": {"content": "x"}}) + "\n")
        self.assertTrue(transcript.limit_hit(p))
        with open(p, "a") as f:  # someone spoke after it: no longer stopped on it
            f.write(json.dumps({"type": "user", "timestamp": ts(), "message": {"content": "continue"}}) + "\n")
        self.assertIsNone(transcript.limit_hit(p))
        self.assertIsNone(transcript.limit_hit(None))

    def test_pick(self):
        s = Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db"))
        use = {"one": acct(("weekly", 96), ("fable", 10)), "two": acct(("weekly", 40), ("fable", 100)),
               "spare": acct(("weekly", 0))}
        opus = {"id": "x", "provider": "claude", "account": "one", "model": "claude-opus-5-5"}
        fable = {**opus, "model": "claude-fable-5-1"}
        self.assertEqual(handoff.why_move(s, opus, use, CFG), ("one at 96%", "two"))  # not spare, though emptier
        self.assertEqual(handoff.why_move(s, fable, use, CFG), ("one at 96%", "spare"))  # two's Fable weekly is spent
        use["spare"] = acct(("weekly", 0), ("fable", 96))
        self.assertIsNone(handoff.why_move(s, fable, use, CFG))  # the reserve is out too
        use["spare"] = acct(("weekly", 0), stale=True)
        self.assertEqual(handoff.why_move(s, fable, use, CFG)[1], "spare")  # a reserve's stale reading still counts
        self.assertIsNone(handoff.why_move(s, fable, use, {**CFG, "reserve": []}))  # a non-reserve's does not
        use["spare"] = acct(("weekly", 0))
        self.assertEqual(handoff.why_move(s, fable, use, {**CFG, "reserve": []})[1], "spare")
        use["one"] = acct(("weekly", 50), ("fable", 97))
        self.assertIsNone(handoff.why_move(s, opus, use, CFG))  # Fable weekly does not limit Opus
        self.assertEqual(handoff.why_move(s, fable, use, {**CFG, "reserve": []}), ("one at 97%", "spare"))
        self.assertIsNone(handoff.why_move(s, fable, use, {**CFG, "reserve": [], "parked": ["spare"]}))  # parked: never picked
        use["two"] = acct(("weekly", 10), stale=True)
        use["one"] = acct(("weekly", 99))
        self.assertEqual(handoff.why_move(s, opus, use, CFG)[1], "spare")  # two's stale reading is not trusted
        self.assertIsNone(handoff.why_move(s, opus, use, {**CFG, "enabled": False}))


class AntigravityQuotaTests(unittest.TestCase):
    def test_quota_hit_is_read_from_the_cli_log(self):
        from switchboard import antigravity
        d = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(d, "log"))
        now = time.time()
        stamp = time.strftime("%m%d %H:%M:%S", time.localtime(now - 600))
        with open(os.path.join(d, "log", "cli-x.log"), "w") as f:
            f.write("I0101 00:00:00.000001 1 a.go:1] fine\n"
                    f"E{stamp}.000001 7 errorreport.go:307] generating: RESOURCE_EXHAUSTED (code 429): Individual quota "
                    "reached. Resets in 2h0m30s.\n")
        hit = antigravity.quota_hit(d, now=now)
        self.assertAlmostEqual(hit["at"], now - 600, delta=2)
        self.assertAlmostEqual(hit["resets"], now - 600 + 7230, delta=2)
        self.assertIsNone(antigravity.quota_hit(tempfile.mkdtemp(dir=TMP), now=now))
        self.assertEqual(handoff.used({"limits": [{"key": "quota", "used": None}]}, "m"), 0)
        self.assertEqual(handoff.used({"limits": [{"key": "weekly", "used": 20}, {"key": "other_weekly", "used": 99}]}, "m"), 20)

    def test_default_graceful_drain_to_zero_never_hard_cuts_at_95(self):
        from unittest import mock
        s = Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db"))
        cfg = handoff.settings(s)
        self.assertEqual(cfg["at"], 100)
        accts = [{"name": "antigravity-a", "kind": "antigravity", "config_dir": "/a"},
                 {"name": "antigravity-b", "kind": "antigravity", "config_dir": "/b"}]
        ag = {"id": "g1", "provider": "antigravity", "account": "antigravity-a", "model": "gemini-4-neon-xhigh"}
        use = {"antigravity-a": acct(("session", 14), ("weekly", 95)),
               "antigravity-b": acct(("session", 7), ("weekly", 60))}
        with mock.patch.object(handoff.discovery, "accounts", return_value=accts):
            self.assertIsNone(handoff.why_move(s, ag, use, cfg))
            use["antigravity-a"] = acct(("session", 14), ("weekly", 99))
            self.assertIsNone(handoff.why_move(s, ag, use, cfg))
            use["antigravity-a"] = acct(("session", 14), ("weekly", 100))
            self.assertEqual(handoff.why_move(s, ag, use, cfg),
                             ("antigravity-a at 100%", "antigravity-b"))
            ag2 = {**ag, "account": "antigravity-b"}
            use2 = {"antigravity-a": acct(("session", 14), ("weekly", 95)),
                    "antigravity-b": acct(("session", 7), ("weekly", 100))}
            self.assertEqual(handoff.why_move(s, ag2, use2, cfg),
                             ("antigravity-b at 100%", "antigravity-a"))

    def test_antigravity_handoff_picks_reserve_fallback_and_detects_429(self):
        from unittest import mock
        from switchboard.terminals import Term
        s = Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db"))
        accts = [{"name": "antigravity", "kind": "antigravity", "config_dir": "/a"},
                 {"name": "antigravity-reserve", "kind": "antigravity", "config_dir": "/b"}]
        use = {"antigravity": acct(("session", 40), ("weekly", 95)),
               "antigravity-reserve": acct(("session", 0), ("weekly", 0))}
        cfg = {"enabled": True, "at": 95, "reserve": ["reserve", "antigravity-reserve"], "parked": []}
        ag = {"id": "g1", "provider": "antigravity", "account": "antigravity", "model": "gemini-4-neon-high"}
        with mock.patch.object(handoff.discovery, "accounts", return_value=accts):
            self.assertEqual(handoff.why_move(s, ag, use, cfg), ("antigravity at 95%", "antigravity-reserve"))
            use["antigravity"] = acct(("session", 40), ("weekly", 94))
            self.assertIsNone(handoff.why_move(s, ag, use, cfg))
        t = Term("g1", {})
        t.provider = "antigravity"
        t.last_output = 1700000000.0
        t.screen.feed("> do work\r\n⚠ RESOURCE_EXHAUSTED (code 429): Quota reached.\r\n────────\r\n>\r\n────────\r\n? for shortcuts")
        h = handoff.Handoff(mock.Mock(s=s))
        hit = h.limit_hit(ag, t)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "quota")


class MoveTests(PlansMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        assert provider_ban.is_banned("claude", self.h.s)
        provider_ban.set_policy(self.h.s, {"banned": []}, actor="owner")
        self.use = {"one": acct(("weekly", 50)), "two": acct(("weekly", 20)), "spare": acct(("weekly", 0))}
        self.h.handoff.usage = lambda: self.use
        self.h.s.set_setting("handoff", CFG)
        self.aid = "w" + str(int(time.time() * 1000) % 10_000_000)
        self.h.s.add_agent({"id": self.aid, "project": "p", "title": "w", "provider": "claude", "account": "one",
                            "model": "claude-opus-5-5", "mode": "terminal", "session_id": None, "cwd": TMP,
                            "state": "idle"})

    def tearDown(self):
        if self.h.t.running(self.aid):
            self.h.t.exit_cli(self.aid)
        super().tearDown()

    def test_gather_moves_every_agent_to_one_account(self):
        self.h.s.add_agent({"id": self.aid + "b", "project": "p", "title": "b", "provider": "claude", "account": "spare",
                            "model": "claude-opus-5-5", "mode": "terminal", "session_id": None, "cwd": TMP,
                            "state": "stopped"})
        r = self.h.gather("two")
        self.assertEqual(sorted(r["moved"]), [self.aid, self.aid + "b"])  # neither is running: set at once
        self.assertEqual({self.h.s.agent(i)["account"] for i in r["moved"]}, {"two"})
        self.assertEqual(self.h.default_accounts()["claude"], "two")
        self.h.s.set_setting("gathering", {self.aid: "one"})  # one left waiting moves on a tick once it is not busy
        self.h.gather_tick()
        self.assertEqual(self.h.s.agent(self.aid)["account"], "one")
        self.assertEqual(self.h.s.setting("gathering"), {})
        self.assertRaises(LookupError, self.h.gather, "nobody")
        self.h.t.launch(self.h.s.agent(self.aid))  # idle gather with no background work does not burn a nudge turn
        self.assertEqual(self.h.gather("two")["waiting"], [self.aid])
        self.h.gather_tick()
        self.assertIsNone(self.h.s.one("SELECT 1 FROM messages WHERE to_agent=? AND body LIKE ?", (self.aid, "%moved every agent%")))
        # with an active job, gather nudges so the agent restarts/monitors it after the relaunch
        self.assertTrue(wait_for(lambda: self.aid not in self.h.t.switching and self.h.t.status(self.h.s.agent(self.aid))["state"] == "idle", 20))
        self.h.s.x("INSERT INTO jobs(id,name,project,agent,host,state,created_at) VALUES('j-1','watch','p',?,'node-1','running',?)",
                   (self.aid, ts()))
        self.assertEqual(self.h.gather("one")["waiting"], [self.aid])
        self.h.gather_tick()
        self.assertTrue(self.h.s.one("SELECT 1 FROM messages WHERE to_agent=? AND body LIKE ?", (self.aid, "%moved every agent%")))

    def transcript(self):
        return os.path.join(os.environ["FAKE_PROJECTS"], "fake", self.h.s.agent(self.aid)["session_id"] + ".jsonl")

    def users(self):
        try:
            with open(self.transcript()) as f:
                rows = [json.loads(l) for l in f]
        except OSError:
            return []
        return [r["message"]["content"][0]["text"] for r in rows if r["type"] == "user" and
                isinstance(r["message"]["content"], list)]

    def launched_on(self):
        return [os.path.basename(l["CLAUDE_CONFIG_DIR"] or "") for l in launches() if l.get("SB_AGENT") == self.aid]

    def test_limit_mid_step_moves_and_continues_once(self):
        self.h.t.launch(self.h.s.agent(self.aid))
        self.assertTrue(wait_for(lambda: self.h.t.status(self.h.s.agent(self.aid))["state"] == "idle", 10))
        time.sleep(0.2)
        os.makedirs(os.path.dirname(self.transcript()), exist_ok=True)
        with open(self.transcript(), "a") as f:
            f.write(json.dumps(limit_line()) + "\n")
        self.use["one"] = acct(("weekly", 100))
        self.h.handoff.tick()
        self.assertTrue(wait_for(lambda: self.h.s.agent(self.aid)["account"] == "two" and self.h.t.running(self.aid)
                                 and self.aid not in self.h.t.switching, 40))
        self.assertEqual(self.launched_on(), ["cfg-one", "cfg-two"])
        self.assertTrue(wait_for(lambda: (self.h.t.tick(), any("ran out (weekly limit)" in u for u in self.users()))[1],
                                 30))
        for _ in range(3):  # the notice is behind it now: no second move, no second continue
            self.h.handoff.tick()
            self.h.t.tick()
            time.sleep(0.5)
        self.assertEqual(sum("ran out" in u for u in self.users()), 1)
        self.assertEqual(self.launched_on(), ["cfg-one", "cfg-two"])
        self.assertTrue(self.h.s.one("SELECT 1 n FROM notifications WHERE kind='handoff' AND agent=?", (self.aid,)))

    def test_near_limit_moves_at_the_turn_boundary(self):
        self.h.t.launch(self.h.s.agent(self.aid))
        self.assertTrue(wait_for(lambda: self.h.t.status(self.h.s.agent(self.aid))["state"] == "idle", 10))
        self.use["one"] = acct(("weekly", 96))
        m, _ = self.h.s.enqueue(self.aid, "next task", idem="nt-1")
        # delivery notices the account is nearly out, moves first, then types the message on the new account
        self.assertTrue(wait_for(lambda: (self.h.t.tick(), self.h.s.message(m["id"])["state"] == "done")[1], 60))
        self.assertEqual(self.h.s.agent(self.aid)["account"], "two")
        self.assertEqual(self.launched_on(), ["cfg-one", "cfg-two"])
        self.assertEqual(self.users(), ["next task"])  # no continue: nothing was cut off

    def test_stopped_agent_starts_on_an_account_with_room(self):
        self.use["one"] = acct(("weekly", 100))
        self.h.t.launch(self.h.s.agent(self.aid))
        self.assertEqual(self.h.s.agent(self.aid)["account"], "two")
        self.assertTrue(wait_for(lambda: self.launched_on(), 10))  # the CLI records its own start a moment later
        self.assertEqual(self.launched_on(), ["cfg-two"])

    def test_owner_toggle_after_a_limit_continues(self):
        self.h.t.launch(self.h.s.agent(self.aid))
        self.assertTrue(wait_for(lambda: self.h.t.status(self.h.s.agent(self.aid))["state"] == "idle", 10))
        os.makedirs(os.path.dirname(self.transcript()), exist_ok=True)
        with open(self.transcript(), "a") as f:
            f.write(json.dumps(limit_line("five_hour")) + "\n")
        self.h.s.set_setting("handoff", {**CFG, "enabled": False})  # the owner toggles by hand
        self.h.switch_account(self.aid, "spare", confirm=True)
        self.assertTrue(wait_for(lambda: (self.h.t.tick(), any("ran out (session limit)" in u for u in self.users()))[1],
                                 40))


class CompactSwitchTests(PlansMixin, unittest.TestCase):
    """Large-context account switches start fresh with a compact carry-over; idle agents with no queue stay put."""

    def test_compact_switch_replaces_cold_resume_with_brief_and_memory(self):
        from unittest import mock
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        h.s.upsert_project({"id": "p", "name": "P"})
        sid = "sid-big-450k"
        h.s.add_agent({"id": "a1", "project": "p", "title": "a1", "provider": "codex", "account": "one",
                       "model": "gpt-6.3-astra", "mode": "terminal", "session_id": sid, "cwd": TMP, "state": "idle"})
        h.s.set_agent("a1", context_tokens=420_000)
        h.s.x("INSERT INTO jobs(id,name,project,agent,host,state,created_at) VALUES('job-99','bench','p','a1','node-1','running',?)",
              (ts(),))
        h.s.x("INSERT INTO work(project,agent,title,status,created_at,updated_at) VALUES('p','a1','Finish sweep','doing',?,?)",
              (ts(), ts()))
        tpath = os.path.join(os.environ["FAKE_PROJECTS"], "fake", sid + ".jsonl")
        os.makedirs(os.path.dirname(tpath), exist_ok=True)
        with open(tpath, "w") as f:
            f.write(json.dumps({"type": "user", "timestamp": ts(), "message": {"role": "user", "content": "run the benchmark"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "timestamp": ts(), "message": {"model": "gpt-6.3-astra",
                               "content": [{"type": "text", "text": "launched job-99 on node-1"}]}}) + "\n")
        h.s.set_agent("a1", context_tokens=50_000)
        self.assertFalse(handoff.should_compact(h.s, h.s.agent("a1")))
        h.s.set_agent("a1", context_tokens=420_000)
        self.assertTrue(handoff.should_compact(h.s, h.s.agent("a1")))
        with mock.patch.object(handoff.discovery, "transcript_path", return_value=tpath), \
                mock.patch("switchboard.memory.session_ended", return_value=77):
            self.assertTrue(handoff.prepare_compact_switch(h, h.s.agent("a1"), "one", "two"))
        cur = h.s.agent("a1")
        self.assertIsNone(cur["session_id"])
        self.assertEqual(cur["context_tokens"], 0)
        carry = handoff.take_carry(h.s, "a1")
        self.assertIn("420k tokens", carry)
        self.assertIn("sb memory 77", carry)
        self.assertIn("job-99", carry)
        self.assertIn("Finish sweep", carry)
        self.assertIn(tpath, carry)
        self.assertEqual(handoff.take_carry(h.s, "a1"), "")

    def test_antigravity_cross_account_handoff_preserves_actions_results_and_full_tail_under_80k(self):
        from unittest import mock
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        h.s.upsert_project({"id": "alpha", "name": "Alpha"})
        sid = "agy-sid-42"
        h.s.add_agent({"id": "g-worker", "project": "alpha", "title": "g-worker", "provider": "antigravity",
                       "account": "antigravity", "model": "gemini-4-neon-high", "mode": "terminal",
                       "session_id": sid, "cwd": TMP, "state": "idle"})
        h.s.set_agent("g-worker", context_tokens=35_000)
        self.assertTrue(handoff.should_compact(h.s, h.s.agent("g-worker"), "antigravity", "antigravity-b"))
        h.s.x("INSERT INTO notes(project,agent,text,created_at) VALUES('alpha','alpha-lead','Keep GPUs full',?)",
              (ts(),))

        tdir = tempfile.mkdtemp(dir=TMP)
        tpath = os.path.join(tdir, "transcript.jsonl")
        long_reply = "Completed step 1.\n" + ("Detailed verification metrics line.\n" * 25) + "NEXT: run step 2 on gpu-3."
        steps = [
            {"type": "USER_INPUT", "created_at": ts(), "content": "<USER_REQUEST>\nVerify parity and launch soak\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "created_at": ts(), "content": "", "tool_calls": [
                {"name": "edit_file", "args": {"Path": "/tmp/soak.py"}},
                {"name": "run_command", "args": {"CommandLine": "python3 -m unittest tests.test_soak"}},
            ]},
            {"type": "GENERIC", "created_at": ts(), "content": "Created At: now\nCompleted At: now\nMade 1 replacement in /tmp/soak.py"},
            {"type": "GENERIC", "created_at": ts(), "content": "Created At: now\nCompleted At: now\nCommand exited with code 0.\nRan 12 tests in 0.8s OK"},
            {"type": "PLANNER_RESPONSE", "created_at": ts(), "content": long_reply, "tool_calls": []},
        ]
        with open(tpath, "w") as f:
            for st in steps:
                f.write(json.dumps(st) + "\n")

        with mock.patch.object(handoff.discovery, "transcript_path", return_value=tpath), \
                mock.patch("switchboard.memory.session_ended", return_value=888):
            self.assertTrue(handoff.prepare_compact_switch(
                h, h.s.agent("g-worker"), "antigravity", "antigravity-b",
                screen_tail="> Verify parity\n⚠ RESOURCE_EXHAUSTED (code 429)",
            ))
        carry = handoff.take_carry(h.s, "g-worker")
        self.assertIn("sb memory 888", carry)
        self.assertIn("Verify parity and launch soak", carry)
        self.assertIn("edit_file: /tmp/soak.py", carry)
        self.assertIn("run_command: python3 -m unittest tests.test_soak", carry)
        self.assertIn("Command exited with code 0.", carry)
        self.assertIn("NEXT: run step 2 on gpu-3.", carry)
        self.assertIn("Keep GPUs full", carry)
        self.assertIn("RESOURCE_EXHAUSTED (code 429)", carry)

    def test_lazy_handoff_leaves_dormant_idle_agent_alone(self):
        from unittest import mock
        h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        provider_ban.set_policy(h.s, {"banned": []}, actor="owner")
        h.s.upsert_project({"id": "p", "name": "P"})
        h.s.add_agent({"id": "idle1", "project": "p", "title": "idle1", "provider": "claude", "account": "one",
                       "model": "claude-opus-5-5", "mode": "terminal", "session_id": "s1", "cwd": TMP, "state": "idle"})
        h.s.set_setting("handoff", CFG)
        use = {"one": acct(("weekly", 99)), "two": acct(("weekly", 10)), "spare": acct(("weekly", 0))}
        h.handoff.usage = lambda: use
        with mock.patch.object(h.t, "running", return_value=True), \
                mock.patch.object(h.t, "term", return_value=None), \
                mock.patch.object(h.t, "busy", return_value=False), \
                mock.patch.object(h.t, "status", return_value={"state": "idle"}), \
                mock.patch.object(h.handoff, "move") as mv:
            h.handoff.tick()
            mv.assert_not_called()
            h.s.enqueue("idle1", "wake up", frm="owner")
            h.handoff.tick()
            mv.assert_called_once()


if __name__ == "__main__":
    unittest.main()
