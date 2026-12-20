"""The owner's inbox: open decisions and needs per project; answering, dismissing and acknowledging cross them off
and tell the asking agent; a decision cannot be filed under an unknown agent's name; the overview carries a badge.
Run: python3 -m unittest tests.test_inbox
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbinbox-")
os.environ.setdefault("SB_STATE", os.path.join(TMP, "state"))
os.environ.setdefault("SB_WORKSPACE", os.path.join(TMP, "ws"))
os.environ.setdefault("SB_CLAUDE_BIN", os.path.join(HERE, "fake_cli.py"))
os.environ.setdefault("SB_CODEX_BIN", os.path.join(HERE, "fake_cli.py"))

from switchboard import inbox  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, new_id, now  # noqa: E402


def new_hub():
    h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
    h.s.upsert_project({"id": "alpha", "name": "Alpha"})
    h.s.upsert_project({"id": "beta", "name": "Beta"})
    for aid, pid in (("a1", "alpha"), ("b1", "beta")):
        h.s.add_agent({"id": aid, "project": pid, "title": aid, "provider": "claude", "account": "one",
                       "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
    return h


def ask(h, agent, question, options=(), project=None):
    did = new_id("d")
    project = project or h.s.agent(agent)["project"]
    h.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at) VALUES(?,?,?,?,?,?)",
          (did, project, agent, question, __import__("json").dumps(list(options)), now()))
    h.notify(agent, f"asks: {question}", kind="decision", idem=f"decision:{did}", project=project)
    return did


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()
        self.d1 = ask(self.h, "a1", "Ship it?", ["yes", "no"])
        self.d2 = ask(self.h, "b1", "Which colour?", ["red", "blue"])
        self.h.notify("a1", "needs you: approve the paid call", level="need", idem="n1")
        self.h.notify("b1", "fyi only", level="info", idem="n2")

    def test_items_per_project_without_duplicates(self):
        allv = inbox.items(self.h)
        self.assertEqual(allv["count"], 3, allv)  # two decisions, one need; the info and the decision echo are not items
        self.assertEqual(allv["by_project"], {"alpha": 2, "beta": 1})
        kinds = {(x["project"], x["kind"]) for x in allv["items"]}
        self.assertEqual(kinds, {("alpha", "decision"), ("alpha", "need"), ("beta", "decision")})
        alpha = inbox.items(self.h, "alpha")
        self.assertEqual([x["agent"] for x in alpha["items"]], ["a1", "a1"])
        self.assertTrue(all(x["age_s"] is not None for x in alpha["items"]))
        self.assertEqual(self.h.overview()["inbox"], {"count": 3, "by_project": {"alpha": 2, "beta": 1}})

    def test_answer_dismiss_and_ack_cross_off_and_tell_the_agent(self):
        r = inbox.done(self.h, self.d1, "yes")
        self.assertEqual(r["state"], "answered")
        self.assertEqual(self.h.s.decision(self.d1)["answer"], "yes")
        msgs = [m["body"] for m in self.h.s.messages("a1")]
        self.assertTrue(any("Owner answered your question" in m for m in msgs), msgs)
        r = inbox.done(self.h, self.d2)
        self.assertEqual(r["state"], "dismissed")
        self.assertEqual(self.h.s.decision(self.d2)["state"], "dismissed")
        self.assertTrue(any("closed your question" in m["body"] for m in self.h.s.messages("b1")))
        need = [x for x in inbox.items(self.h)["items"] if x["kind"] == "need"][0]
        r = inbox.done(self.h, need["id"])
        self.assertEqual(r["state"], "acked")
        self.assertEqual(inbox.items(self.h)["count"], 0)
        self.assertFalse(any("acknowledged" in m["body"] for m in self.h.s.messages("a1")),
                         "a stopped agent is not started just to hear the ack")
        self.h.notify("a1", "a1: results are in", level="need", idem="n3")
        need = [x for x in inbox.items(self.h)["items"] if x["kind"] == "need"][0]
        self.assertEqual(inbox.done(self.h, need["id"], "good, write them up")["state"], "answered")
        self.assertTrue(any("Owner replied to your notice" in m["body"] and "write them up" in m["body"]
                            for m in self.h.s.messages("a1")))
        self.assertEqual(self.h.notifications()["need"], 0, "the decision echoes were acked with their decisions")
        self.assertEqual(inbox.done(self.h, self.d1, "no")["state"], "answered", "a closed item stays as it was")
        self.assertEqual(self.h.s.decision(self.d1)["answer"], "yes")
        with self.assertRaises(LookupError):
            inbox.done(self.h, "n-nope")

    def test_ignore_removes_an_item_without_a_word_to_the_agent(self):
        before = {aid: len(self.h.s.messages(aid)) for aid in ("a1", "b1")}
        self.assertEqual(inbox.done(self.h, self.d2, quiet=True)["state"], "ignored")
        self.assertEqual(self.h.s.decision(self.d2)["state"], "dismissed")
        need = [x for x in inbox.items(self.h)["items"] if x["kind"] == "need"][0]
        self.assertEqual(inbox.done(self.h, need["id"], quiet=True)["state"], "ignored")
        self.assertNotIn(self.d2, [x["id"] for x in inbox.items(self.h)["items"]])
        self.assertNotIn(need["id"], [x["id"] for x in inbox.items(self.h)["items"]])
        self.assertEqual({aid: len(self.h.s.messages(aid)) for aid in ("a1", "b1")}, before, "nobody was told")


class PendingMessageTests(unittest.TestCase):
    def test_queue_only_contains_incoming_unsent_messages_and_cancel_removes_one(self):
        h = new_hub()
        incoming, _ = h.s.enqueue('a1', 'Old pending request', frm='owner')
        h.s.enqueue('b1', 'Outgoing request', frm='owner')
        delivered, _ = h.s.enqueue('a1', 'Already typed', frm='owner')
        h.s.x("UPDATE messages SET state='delivering' WHERE id=?", (delivered['id'],))
        self.assertEqual([m['id'] for m in h.pending_messages('a1')['messages']], [incoming['id']])
        result = h.cancel_message(incoming['id'])
        self.assertEqual(result['state'], 'interrupted')
        self.assertEqual(h.pending_messages('a1')['messages'], [])
        self.assertEqual(h.agent_view(h.s.agent('a1'))['queued'], 0)
        with self.assertRaises(ValueError):
            h.cancel_message(delivered['id'])
        self.assertEqual(h.s.message(delivered['id'])['state'], 'delivering')

class AdoptionTests(unittest.TestCase):
    """A notice no agent filed (a timer, a script) finds a project, and the owner can give it one that sticks."""

    def setUp(self):
        self.h = new_hub()
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.h.s.upsert_project({"id": "alpha", "match": {"cwd": [self.dir]}})

    def test_unit_file_in_a_project_folder_decides(self):
        n = self.h.notify("owner", "cve-watch: exposed", source="cve-watch.service",
                          paths=[os.path.join(self.dir, "systemd", "cve-watch.service"), "/"])
        self.assertEqual((n["project"], n["source"]), ("alpha", "cve-watch"))
        self.assertEqual(self.h.notify("owner", "x", project="beta", paths=[self.dir])["project"], "beta")
        with self.assertRaises(ValueError):
            self.h.notify("owner", "x", project="nope")

    def test_owner_adopts_a_lost_notice_and_its_source_sticks(self):
        a = self.h.notify("owner", "disk-watch: /data 91% full")
        b = self.h.notify("owner", "disk-watch: /home 95% full")
        other = self.h.notify("owner", "no prefix here")
        self.assertEqual(inbox.items(self.h)["by_project"], {"unsorted": 3})
        r = self.h.adopt(a["id"], "beta")
        self.assertEqual((r["source"], r["moved"]), ("disk-watch", 2))
        self.assertEqual(inbox.items(self.h)["by_project"], {"beta": 2, "unsorted": 1})
        self.assertEqual(self.h.notify("owner", "disk-watch: /var 99% full")["project"], "beta")
        self.assertEqual(self.h.adopt(other["id"], "alpha")["source"], None)
        self.assertIsNone(self.h.notify("owner", "another stray")["project"])
        with self.assertRaises(ValueError):
            self.h.adopt(b["id"], "nope")


class LeadRoutingTests(unittest.TestCase):
    """Non-lead workers' sb ask / sb notify route to their project lead; only leads escalate to the owner's inbox."""

    def setUp(self):
        self.h = new_hub()
        self.h.s.add_agent({"id": "a2", "project": "alpha", "title": "a2", "provider": "claude", "account": "one",
                            "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
        self.h.s.upsert_project({"id": "alpha", "lead": "a1"})

    def test_worker_ask_and_notify_route_to_project_lead(self):
        r_ask = inbox.route_ask(self.h, "a2", "Should we refactor?", ["yes", "no"])
        self.assertIsNotNone(r_ask)
        self.assertEqual((r_ask["routed_to"], r_ask["state"]), ("a1", "routed"))
        r_not = inbox.route_notify(self.h, "a2", "Task complete", level="need", idem="k1")
        self.assertIsNotNone(r_not)
        self.assertEqual((r_not["routed_to"], r_not["state"]), ("a1", "routed"))
        # Retrying the same notify idem deduplicates on the lead's queue
        r_dup = inbox.route_notify(self.h, "a2", "Task complete", level="need", idem="k1")
        self.assertEqual(r_dup["id"], r_not["id"])
        msgs = [m for m in self.h.s.messages("a1") if m["from_agent"] == "a2"]
        self.assertEqual(len(msgs), 2)
        self.assertTrue(any("Should we refactor?" in m["body"] and "yes / no" in m["body"] for m in msgs))
        self.assertTrue(any("Task complete" in m["body"] for m in msgs))
        self.assertEqual(inbox.items(self.h)["count"], 0, "nothing hit the owner's inbox")

    def test_lead_solo_info_owner_and_paused_lead_bypass_routing(self):
        self.assertIsNone(inbox.route_ask(self.h, "a1", "Needs owner rule override"))  # caller is the lead
        self.assertIsNone(inbox.route_notify(self.h, "a1", "Escalating rule violation"))
        self.assertIsNone(inbox.route_ask(self.h, "b1", "Solo project question"))  # solo agent is its own lead
        self.assertIsNone(inbox.route_notify(self.h, "a2", "fyi", level="info"))  # info never hits inbox
        self.assertIsNone(inbox.route_notify(self.h, "owner", "cron alert", project="alpha"))  # external script
        self.h.s.set_agent("a1", paused=1)
        self.assertIsNone(inbox.route_ask(self.h, "a2", "Lead is paused"))  # paused lead falls through to owner

    def test_http_decisions_and_notifications_route_workers_to_lead(self):
        import http.client
        import json
        import threading
        from http.server import ThreadingHTTPServer
        from switchboard import barrier, hub as hubmod

        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubmod.make_handler(self.h))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_port
        old_hosts = hubmod.ALLOWED_HOSTS
        hubmod.ALLOWED_HOSTS = {f"127.0.0.1:{port}"}
        try:
            def post(path, body):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request("POST", path, json.dumps(body), {
                    "Content-Type": "application/json",
                    "Host": f"127.0.0.1:{port}",
                    barrier.OWNER_TOKEN_HEADER: self.h.owner_token,
                })
                r = c.getresponse()
                return r.status, json.loads(r.read().decode())

            # Non-lead worker -> routed to project lead a1, nothing added to owner inbox
            st, d = post("/api/decisions", {"agent": "a2", "question": "Pick A or B?", "options": ["A", "B"]})
            self.assertEqual((st, d.get("routed_to"), d.get("state")), (200, "a1", "routed"))
            st, n = post("/api/notifications", {"agent": "a2", "text": "Worker done", "level": "need", "idem": "w1"})
            self.assertEqual((st, n.get("routed_to"), n.get("state")), (200, "a1", "routed"))
            self.assertEqual(inbox.items(self.h)["count"], 0)
            # Project lead -> reaches owner inbox
            st, d2 = post("/api/decisions", {"agent": "a1", "question": "Rule exception?", "options": ["allow", "deny"]})
            self.assertEqual((st, d2.get("state")), (200, "open"))
            self.assertNotIn("routed_to", d2)
            st, n2 = post("/api/notifications", {"agent": "a1", "text": "Lead escalation", "level": "need", "idem": "l1"})
            self.assertEqual((st, n2.get("level")), (200, "need"))
            self.assertNotIn("routed_to", n2)
            self.assertEqual(inbox.items(self.h)["count"], 2)
        finally:
            hubmod.ALLOWED_HOSTS = old_hosts
            srv.shutdown()
            srv.server_close()


class ExpireTests(unittest.TestCase):
    """inbox.expire clears stale waiting, stuck, quota, gone-agent, and 24h+ need notices while keeping live ones."""

    def test_expire_waiting_stuck_quota_and_ttl(self):
        import time
        from unittest import mock
        from switchboard import antigravity, discovery
        from switchboard.store import iso_from_epoch

        h = new_hub()
        t0 = time.time()
        # 1. Stale waiting (not running, >30s old) -> expires; brand-new waiting (5s old) -> stays
        w_old = h.notify("a1", "is waiting for you in its terminal: has a choice open", kind="waiting", idem="w-old")
        h.s.x("UPDATE notifications SET created_at=? WHERE id=?", (iso_from_epoch(t0 - 120), w_old["id"]))
        w_new = h.notify("b1", "is waiting for you in its terminal: has a choice open", kind="waiting", idem="w-new")
        h.s.x("UPDATE notifications SET created_at=? WHERE id=?", (iso_from_epoch(t0 - 5), w_new["id"]))
        # 2. Stuck held-120 whose message was already delivered -> expires; still-queued with live dialog -> stays
        m_done, _ = h.s.enqueue("a1", "hello", frm="owner")
        h.s.x("UPDATE messages SET state='done' WHERE id=?", (m_done["id"],))
        s_done = h.notify("a1", "1 message for a1 is held behind its open question", kind="stuck",
                          idem=f"held-120:a1:{m_done['id']}")
        m_live, _ = h.s.enqueue("b1", "wait", frm="owner")
        s_live = h.notify("b1", "1 message for b1 is held behind its open question", kind="stuck",
                          idem=f"held-120:b1:{m_live['id']}")
        h.s.x("UPDATE notifications SET created_at=? WHERE id=?", (iso_from_epoch(t0 - 120), s_live["id"]))
        # 3. Expired quota (reset in past) -> expires; active quota -> stays
        q_old = h.notify(None, "agy1: quota ran out", kind="quota", idem="q1", project="alpha", source="agy1")
        q_act = h.notify(None, "agy2: quota ran out", kind="quota", idem="q2", project="alpha", source="agy2")
        # 4. 25h old notify -> expires; 25h old open decision on live agent -> stays
        n_old = h.notify("a1", "old transient alert", level="need", idem="old-n")
        h.s.x("UPDATE notifications SET created_at=? WHERE id=?", (iso_from_epoch(t0 - 25 * 3600), n_old["id"]))
        d_old = ask(h, "a1", "Still waiting for your call?", ["yes", "no"])
        h.s.x("UPDATE decisions SET created_at=? WHERE id=?", (iso_from_epoch(t0 - 25 * 3600), d_old))

        fake_term = mock.Mock()
        fake_term.dialog.return_value = "has a choice open"
        fake_term.view.return_value = (True, False, "")
        accts = [{"name": "agy1", "kind": "antigravity", "config_dir": "/a1"},
                 {"name": "agy2", "kind": "antigravity", "config_dir": "/a2"}]
        with mock.patch.object(h.t, "running", side_effect=lambda aid: aid == "b1"), \
                mock.patch.object(h.t, "term", side_effect=lambda aid: fake_term if aid == "b1" else None), \
                mock.patch.object(discovery, "accounts", return_value=accts), \
                mock.patch.object(antigravity, "quota_hit", side_effect=lambda d, now=None:
                                  {"at": t0 - 7200, "resets": t0 - 60} if d == "/a1" else {"at": t0 - 60, "resets": t0 + 3600}), \
                mock.patch.object(antigravity, "subscription_usage", return_value=(None, None)):
            cleared = inbox.expire(h, now_s=t0)
        self.assertEqual(cleared, 4)
        remaining = {x["id"] for x in inbox.items(h)["items"]}
        self.assertEqual(remaining, {w_new["id"], s_live["id"], q_act["id"], d_old})
        self.assertNotIn(w_old["id"], remaining)
        self.assertNotIn(s_done["id"], remaining)
        self.assertNotIn(q_old["id"], remaining)
        self.assertNotIn(n_old["id"], remaining)


class BlockingAttestationTests(unittest.TestCase):
    """sb ask --block [--timeout N] [--pause-dispatch]: 3-state fail-closed human attestation + dispatch hold."""

    def _start_server(self, h):
        import threading
        from http.server import ThreadingHTTPServer
        from switchboard import hub as hubmod

        self._cur_owner_token = h.owner_token
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubmod.make_handler(h))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_port
        old_hosts = hubmod.ALLOWED_HOSTS
        hubmod.ALLOWED_HOSTS = {f"127.0.0.1:{port}"}
        return srv, port, old_hosts

    def _req(self, port, method, path, body=None, headers=None):
        import http.client
        import json
        from switchboard import barrier

        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        hdrs = {"Host": f"127.0.0.1:{port}"}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        if not (headers and "X-Switchboard-Agent" in headers) and getattr(self, "_cur_owner_token", None):
            hdrs[barrier.OWNER_TOKEN_HEADER] = self._cur_owner_token
        if headers:
            hdrs.update(headers)
        c.request(method, path, json.dumps(body) if body is not None else None, hdrs)
        r = c.getresponse()
        return r.status, json.loads(r.read().decode())

    def test_blocking_ask_bypasses_lead_routing_and_validates_flags(self):
        from switchboard import hub as hubmod

        h = new_hub()
        h.s.add_agent({"id": "a2", "project": "alpha", "title": "a2", "provider": "claude", "account": "one",
                       "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
        h.s.upsert_project({"id": "alpha", "lead": "a1"})
        srv, port, old_hosts = self._start_server(h)
        try:
            # pause_dispatch without blocking is rejected
            st, err = self._req(port, "POST", "/api/decisions",
                                {"agent": "a1", "question": "Bad?", "pause_dispatch": True})
            self.assertEqual(st, 400, err)
            # non-lead worker blocking attestation bypasses lead routing and lands in owner inbox/overview
            st, d = self._req(port, "POST", "/api/decisions",
                              {"agent": "a2", "question": "Approve gate?", "options": ["Yes", "No"],
                               "blocking": True, "timeout": 30, "pause_dispatch": True})
            self.assertEqual(st, 200, d)
            self.assertEqual(d["state"], "open")
            self.assertTrue(d["blocking"])
            self.assertTrue(d["pause_dispatch"])
            self.assertIsNotNone(d["expires_at"])
            self.assertNotIn("routed_to", d)
            ov_decs = [x for x in h.overview()["decisions"] if x["id"] == d["id"]]
            self.assertEqual(len(ov_decs), 1)
            self.assertTrue(ov_decs[0]["blocking"])
            self.assertTrue(ov_decs[0]["pause_dispatch"])
            ib_items = [x for x in inbox.items(h)["items"] if x["id"] == d["id"]]
            self.assertEqual(len(ib_items), 1)
            self.assertTrue(ib_items[0]["blocking"])
            self.assertTrue(ib_items[0]["pause_dispatch"])
        finally:
            hubmod.ALLOWED_HOSTS = old_hosts
            srv.shutdown()
            srv.server_close()

    def test_blocking_wait_answered_ignored_timeout_and_cancelled(self):
        import threading
        import time
        from switchboard import hub as hubmod

        h = new_hub()
        srv, port, old_hosts = self._start_server(h)
        try:
            # 1. ANSWERED (hub-stamped, wakes immediately, no duplicate chat message enqueued)
            st, d1 = self._req(port, "POST", "/api/decisions",
                               {"agent": "a1", "question": "Proceed?", "options": ["Yes", "No"],
                                "blocking": True, "timeout": 30})
            self.assertEqual(st, 200)
            got = {}

            def waiter(did):
                got["res"] = self._req(port, "GET", f"/api/decisions/{did}/wait?timeout=10")

            th = threading.Thread(target=waiter, args=(d1["id"],))
            th.start()
            time.sleep(0.1)
            st_a, ans = self._req(port, "POST", f"/api/inbox/{d1['id']}/done", {"answer": "Yes", "from": "owner"})
            self.assertEqual((st_a, ans["state"]), (200, "answered"))
            th.join(timeout=5)
            self.assertFalse(th.is_alive())
            wst, wout = got["res"]
            self.assertEqual(wst, 200)
            self.assertEqual(wout["status"], "ANSWERED")
            self.assertEqual(wout["token"], "ANSWERED:Yes")
            self.assertEqual(wout["choice"], "Yes")
            self.assertEqual(wout["answered_by"], "owner")
            self.assertEqual(wout["exit_code"], 0)
            self.assertIsNotNone(wout["answered_at"])
            self.assertEqual(h.s.messages("a1"), [], "blocking attestation does not enqueue duplicate terminal mail")

            # 2. IGNORED via owner Ignore click
            st, d2 = self._req(port, "POST", "/api/decisions",
                               {"agent": "a1", "question": "Ignore me?", "options": ["A", "B"],
                                "blocking": True, "timeout": 30})
            self.assertEqual(st, 200)
            got.clear()
            th = threading.Thread(target=waiter, args=(d2["id"],))
            th.start()
            time.sleep(0.1)
            st_i, ign = self._req(port, "POST", f"/api/inbox/{d2['id']}/done", {"quiet": True, "from": "owner"})
            self.assertEqual((st_i, ign["state"]), (200, "ignored"))
            th.join(timeout=5)
            self.assertFalse(th.is_alive())
            self.assertEqual((got["res"][0], got["res"][1]["status"], got["res"][1]["exit_code"], got["res"][1]["timed_out"]),
                             (200, "IGNORED", 124, False))

            # 3. IGNORED via timeout (Detected Erasure)
            st, d3 = self._req(port, "POST", "/api/decisions",
                               {"agent": "a1", "question": "No response?", "options": ["A", "B"],
                                "blocking": True, "timeout": 1})
            self.assertEqual(st, 200)
            wst3, wout3 = self._req(port, "GET", f"/api/decisions/{d3['id']}/wait?timeout=5")
            self.assertEqual(wst3, 200)
            self.assertEqual((wout3["status"], wout3["token"], wout3["exit_code"], wout3["timed_out"]),
                             ("IGNORED", "IGNORED", 124, True))
            self.assertEqual(h.s.decision(d3["id"])["state"], "ignored")
            self.assertEqual(inbox.items(h)["count"], 0, "timed-out blocking decision clears its notification")

            # 4. CANCELLED via explicit stop
            st, d4 = self._req(port, "POST", "/api/decisions",
                               {"agent": "a1", "question": "Cancel me?", "options": ["A", "B"],
                                "blocking": True, "timeout": 30})
            self.assertEqual(st, 200)
            got.clear()
            th = threading.Thread(target=waiter, args=(d4["id"],))
            th.start()
            time.sleep(0.1)
            st_c, can = self._req(port, "POST", f"/api/decisions/{d4['id']}/cancel", {"from": "owner"})
            self.assertEqual((st_c, can["state"]), (200, "cancelled"))
            th.join(timeout=5)
            self.assertFalse(th.is_alive())
            self.assertEqual((got["res"][0], got["res"][1]["status"], got["res"][1]["token"], got["res"][1]["exit_code"]),
                             (200, "CANCELLED", "CANCELLED", 2))
        finally:
            hubmod.ALLOWED_HOSTS = old_hosts
            srv.shutdown()
            srv.server_close()

    def test_pause_dispatch_holds_new_dispatches_never_kills_running_jobs_and_releases(self):
        import json
        from unittest import mock
        from switchboard import jobs, queues
        from switchboard.store import iso_from_epoch
        import time

        h = new_hub()
        queues.init(h.s)
        queues.enqueue(h.s, "alpha", {"title": "alpha-work", "pool": "gpu", "key": "k-a", "command": "echo a"})
        queues.enqueue(h.s, "beta", {"title": "beta-work", "pool": "gpu", "key": "k-b", "command": "echo b"})
        # Seed one already-running GPU job and one queued job on alpha
        h.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,reason,created_at,started_at) "
              "VALUES('job-run','gpu-live','alpha','a1','local','sb-job-run.service',?,?,4,4096,24000,2,'running','running',?,?)",
              (TMP, json.dumps(["sleep", "60"]), now(), now()))
        h.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,reason,created_at) "
              "VALUES('job-q','gpu-queued','alpha','a1',NULL,'sb-job-q.service',?,?,4,4096,24000,2,'queued','waiting',?)",
              (TMP, json.dumps(["echo", "hi"]), now()))

        did = new_id("d")
        exp = iso_from_epoch(time.time() + 120)
        h.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at,blocking,pause_dispatch,expires_at) "
              "VALUES(?,?,?,?,?,?,1,1,?)", (did, "alpha", "a1", "Safe to continue?", '["yes","no"]', now(), exp))

        # Active pause holds alpha dispatches, never beta
        self.assertIsNotNone(inbox.dispatch_paused(h.s, project="alpha"))
        self.assertIsNone(inbox.dispatch_paused(h.s, project="beta"))
        with self.assertRaises(ValueError) as ctx:
            h.dispatch({"project": "alpha", "task": "fix bug"})
        self.assertIn("dispatch paused", str(ctx.exception))
        self.assertIsNone(queues.claim(h.s, "alpha", "mgr-a"))
        beta_item = queues.claim(h.s, "beta", "mgr-b")
        self.assertIsNotNone(beta_item)
        # jobs.launch_queued holds alpha's queued job without touching its running GPU job
        cfg = {"hosts": [{"name": "local", "ssh": None, "order": 1}], "jobs": {}}
        with mock.patch.object(jobs, "_launch_one") as m_launch:
            jobs.launch_queued(h, cfg=cfg)
            m_launch.assert_not_called()
        self.assertEqual(h.s.one("SELECT state FROM jobs WHERE id='job-run'")["state"], "running")
        qrow = h.s.one("SELECT state, reason FROM jobs WHERE id='job-q'")
        self.assertEqual(qrow["state"], "queued")
        self.assertIn("dispatch paused", qrow["reason"])
        # Answering releases the hold immediately
        h.answer(did, "yes", by="owner")
        self.assertIsNone(inbox.dispatch_paused(h.s, project="alpha"))
        alpha_item = queues.claim(h.s, "alpha", "mgr-a")
        self.assertIsNotNone(alpha_item)
        self.assertEqual(h.s.one("SELECT state FROM jobs WHERE id='job-run'")["state"], "running")

    def test_agent_cannot_spoof_owner_attestation_but_can_cancel_own(self):
        from unittest import mock
        from switchboard import barrier, hub as hubmod

        h = new_hub()
        srv, port, old_hosts = self._start_server(h)
        try:
            # Agent a1 files a blocking attestation
            with mock.patch.object(barrier, "identify", return_value=barrier.Caller(999, "a1", False, False, True, True)):
                st, d = self._req(port, "POST", "/api/decisions",
                                  {"question": "Confirm?", "options": ["Yes", "No"], "blocking": True, "timeout": 30},
                                  headers={"X-Switchboard-Agent": "a1"})
                self.assertEqual(st, 200, d)
                # a1 CANNOT answer or resolve its own human attestation
                st_ans, _ = self._req(port, "POST", f"/api/decisions/{d['id']}/answer", {"answer": "Yes"},
                                      headers={"X-Switchboard-Agent": "a1"})
                self.assertEqual(st_ans, 409)
                st_done, _ = self._req(port, "POST", f"/api/inbox/{d['id']}/done", {"answer": "Yes"},
                                       headers={"X-Switchboard-Agent": "a1"})
                self.assertEqual(st_done, 409)
            # Another project's agent b1 CANNOT read/wait or cancel a1's decision
            with mock.patch.object(barrier, "identify", return_value=barrier.Caller(998, "b1", False, False, True, True)):
                st_b, _ = self._req(port, "POST", f"/api/decisions/{d['id']}/cancel", {},
                                    headers={"X-Switchboard-Agent": "b1"})
                self.assertEqual(st_b, 409)
            # a1 CAN cancel its own blocking decision (e.g. on SIGINT cleanup)
            with mock.patch.object(barrier, "identify", return_value=barrier.Caller(999, "a1", False, False, True, True)):
                st_c, can = self._req(port, "POST", f"/api/decisions/{d['id']}/cancel", {"reason": "caller stopped"},
                                      headers={"X-Switchboard-Agent": "a1"})
                self.assertEqual((st_c, can["state"]), (200, "cancelled"))
        finally:
            hubmod.ALLOWED_HOSTS = old_hosts
            srv.shutdown()
            srv.server_close()

    def test_sb_cli_ask_block_end_to_end(self):
        import json
        import signal
        import subprocess
        import threading
        import time
        from unittest import mock
        from switchboard import barrier, hub as hubmod

        sb_bin = os.path.join(os.path.dirname(HERE), "bin", "sb")
        h = new_hub()
        srv, port, old_hosts = self._start_server(h)
        env = {k: v for k, v in os.environ.items() if k not in ("SB_AGENT", "SB_HUB")}
        env["SB_HUB"] = f"http://127.0.0.1:{port}"
        env["SB_AGENT"] = "a1"
        try:
            with mock.patch.object(barrier, "identify", return_value=barrier.Caller(999, "a1", False, False, True, True)):
                # 1. Answered -> ANSWERED:B (exit 0)
                p1 = subprocess.Popen([sys.executable, sb_bin, "ask", "--block", "--timeout", "15",
                                       "--options", "A,B,C", "Pick one?"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
                for _ in range(50):
                    decs = h.s.decisions(open_only=True)
                    if decs:
                        break
                    time.sleep(0.05)
                self.assertEqual(len(decs), 1)
                h.answer(decs[0]["id"], "B", by="owner")
                out1, err1 = p1.communicate(timeout=10)
                self.assertEqual(p1.returncode, 0, err1)
                self.assertEqual(out1.strip(), "ANSWERED:B")

                # 2. Timeout -> IGNORED (exit 124) with --json
                p2 = subprocess.run([sys.executable, sb_bin, "ask", "--block", "--timeout", "1", "--json",
                                     "--options", "Yes,No", "Timeout test?"],
                                    capture_output=True, text=True, env=env, timeout=10)
                self.assertEqual(p2.returncode, 124, p2.stderr)
                j2 = json.loads(p2.stdout)
                self.assertEqual((j2["status"], j2["token"], j2["timed_out"], j2["exit_code"]),
                                 ("IGNORED", "IGNORED", True, 124))

                # 3. SIGINT -> CANCELLED (exit 2) and releases dispatch hold
                p3 = subprocess.Popen([sys.executable, sb_bin, "ask", "--block", "--timeout", "30",
                                       "--pause-dispatch", "--options", "Go,Stop", "Interrupt test?"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
                for _ in range(50):
                    decs = h.s.decisions(open_only=True)
                    if decs:
                        break
                    time.sleep(0.05)
                self.assertEqual(len(decs), 1)
                self.assertIsNotNone(inbox.dispatch_paused(h.s, project="alpha"))
                time.sleep(0.2)  # let sb receive the POST response and enter the /wait loop
                p3.send_signal(signal.SIGINT)
                out3, err3 = p3.communicate(timeout=10)
                self.assertEqual(p3.returncode, 2, err3)
                self.assertEqual(out3.strip(), "CANCELLED")
                self.assertEqual(h.s.decision(decs[0]["id"])["state"], "cancelled")
            self.assertIsNone(inbox.dispatch_paused(h.s, project="alpha"))
        finally:
            hubmod.ALLOWED_HOSTS = old_hosts
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
