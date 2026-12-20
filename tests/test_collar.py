"""Unit tests for switchboard/collar.py and deterministic hub collar enforcement.

Exercises real `Hub`, `make_handler` HTTP routes, `Store`, `claims`, and `ledger` in an isolated
temp `SB_STATE` directory (zero live services, zero mocks re-implementing collar logic).
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from switchboard import barrier, branches, chains, claims, collapse, collar, discovery, exhausted, fleet, hub as hubmod, inbox, jobs, ledger, memory, nodes, queues, runner, spawner, store as storemod, ws
from switchboard.hub import Hub, make_handler
from switchboard.store import Store, save_upload


def _write_claude_transcript(path, user_text, assistant_text):
    rows = [
        {"type": "user", "message": {"role": "user", "content": user_text}, "timestamp": "2026-12-10T10:00:00Z"},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": assistant_text}]},
         "timestamp": "2026-12-10T10:00:05Z"},
    ]
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class CollarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-collar-")
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name

        # Keep uploads, PTY discovery, and shared module hooks isolated to this test
        from switchboard import shared as sharedmod, store as storemod, terminals as termmod
        self._old_uploads = storemod.UPLOADS
        self._old_pty_dir = termmod.PTY_DIR
        self._old_read_grants = sharedmod.read_grants
        self._old_outside = sharedmod.outside
        storemod.UPLOADS = os.path.join(self.tmp.name, "uploads")
        termmod.PTY_DIR = os.path.join(self.tmp.name, "pty")

        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        self.hub = Hub(self.store)
        from switchboard import provider_ban
        assert provider_ban.is_banned("claude", self.store)
        provider_ban.set_policy(self.store, {"banned": []}, actor="owner")
        self.hub.s.upsert_project({"id": "alpha", "name": "Alpha"})
        self.hub.s.upsert_project({"id": "beta", "name": "Beta"})
        self.hub.s.upsert_project({"id": "switchboard", "name": "Switchboard"})
        for aid, pid in (
            ("lead-1", "alpha"),
            ("blind-1", "alpha"),
            ("blind-2", "alpha"),
            ("peer-1", "alpha"),
            ("trig-1", "alpha"),
            ("beta-lead", "beta"),
            ("sb-dev", "switchboard"),
        ):
            self.hub.s.add_agent({
                "id": aid,
                "project": pid,
                "title": aid,
                "provider": "claude",
                "account": "acct-1",
                "model": "claude-sonnet-4-5",
                "mode": "terminal",
                "session_id": None,
                "cwd": self.tmp.name,
                "state": "idle",
            })
        self.hub.s.upsert_project({"id": "alpha", "lead": "lead-1"})
        self.hub.s.upsert_project({"id": "beta", "lead": "beta-lead"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        self.port = self.srv.server_port
        self._old_hosts = hubmod.ALLOWED_HOSTS
        hubmod.ALLOWED_HOSTS = {f"127.0.0.1:{self.port}"}
        self._agent_procs = {}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        from switchboard import shared as sharedmod, store as storemod, terminals as termmod
        for aid, proc in list(getattr(self, "_agent_procs", {}).items()):
            self.hub.unregister_agent_pid(proc.pid)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        self._agent_procs.clear()
        self.hub.stop_flag.set()
        hubmod.ALLOWED_HOSTS = self._old_hosts
        self.srv.shutdown()
        self.srv.server_close()
        self.store.db.close()
        storemod.UPLOADS = self._old_uploads
        termmod.PTY_DIR = self._old_pty_dir
        sharedmod.read_grants = self._old_read_grants
        sharedmod.outside = self._old_outside
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def _get_agent_worker(self, agent):
        """Spawn (once per test per agent) a real child process registered in hub.live_agent_pids()."""
        proc = self._agent_procs.get(agent)
        if proc is not None and proc.poll() is None:
            return proc
        worker_code = (
            "import http.client, json, os, sys\n"
            "port = int(os.environ['TEST_PORT'])\n"
            "sys.stdout.write('READY\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line: continue\n"
            "    req = json.loads(line)\n"
            "    hdrs = {'Host': f'127.0.0.1:{port}'}\n"
            "    hdrs.update(req.get('headers') or {})\n"
            "    body = req.get('body')\n"
            "    if req.get('raw_b64') is not None:\n"
            "        import base64\n"
            "        payload = base64.b64decode(req['raw_b64'])\n"
            "    elif body is not None:\n"
            "        hdrs.setdefault('Content-Type', 'application/json')\n"
            "        payload = json.dumps(body).encode('utf-8')\n"
            "    else:\n"
            "        payload = None\n"
            "    c = http.client.HTTPConnection('127.0.0.1', port, timeout=15)\n"
            "    c.request(req['method'], req['path'], payload, hdrs)\n"
            "    r = c.getresponse()\n"
            "    raw = r.read()\n"
            "    c.close()\n"
            "    ctype = r.getheader('Content-Type') or ''\n"
            "    if 'application/json' in ctype:\n"
            "        out_b = json.loads(raw.decode('utf-8', errors='replace')) if raw else None\n"
            "    else:\n"
            "        import base64\n"
            "        out_b = {'_bytes_b64': base64.b64encode(raw).decode('ascii'), '_ctype': ctype}\n"
            "    sys.stdout.write(json.dumps({'status': r.status, 'body': out_b}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("SB_")}
        env["TEST_PORT"] = str(self.port)
        env["SB_AGENT"] = agent
        env["SB_HUB"] = f"http://127.0.0.1:{self.port}"
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", worker_code],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        ready = proc.stdout.readline().strip()
        self.assertEqual(ready, "READY", f"worker for {agent} failed to start")
        self.hub.register_agent_pid(agent, proc.pid)
        self._agent_procs[agent] = proc
        return proc

    def _raw_req(self, method, path, body=None, headers=None, raw_bytes=None):
        """Unauthenticated/custom-header HTTP call directly from this process (for F01/F03 negative tests)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        if raw_bytes is not None:
            payload = raw_bytes
        elif body is not None:
            hdrs.setdefault("Content-Type", "application/json")
            payload = json.dumps(body).encode("utf-8")
        else:
            payload = None
        conn.request(method, path, payload, hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = dict(resp.getheaders())
        conn.close()
        ctype = resp_hdrs.get("Content-Type") or ""
        if "application/json" in ctype:
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
        else:
            parsed = raw
        return resp.status, parsed, resp_hdrs

    def _req(self, method, path, body=None, agent=None, raw_bytes=None, extra_headers=None):
        """Authenticated HTTP call:
        - `agent is None`: authenticated owner with `X-Switchboard-Owner-Token`.
        - `agent is not None`: real live hub-recorded agent child process (`barrier.identify` verified=True).
        """
        if agent is not None:
            import base64
            proc = self._get_agent_worker(agent)
            hdrs = {"X-Switchboard-Agent": agent}
            if extra_headers:
                hdrs.update(extra_headers)
            req = {"method": method, "path": path, "body": body, "headers": hdrs}
            if raw_bytes is not None:
                req["raw_b64"] = base64.b64encode(raw_bytes).decode("ascii")
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertTrue(line, f"worker for {agent} exited unexpectedly")
            res = json.loads(line)
            out = res["body"]
            if isinstance(out, dict) and "_bytes_b64" in out:
                out = base64.b64decode(out["_bytes_b64"])
            return res["status"], out
        hdrs = {barrier.OWNER_TOKEN_HEADER: self.hub.owner_token}
        if extra_headers:
            hdrs.update(extra_headers)
        st, parsed, _ = self._raw_req(method, path, body=body, headers=hdrs, raw_bytes=raw_bytes)
        return st, parsed

    def _events_for(self, aid, kind=None):
        evs = self.hub.s.events(aid, after=0, limit=500)
        return [e for e in evs if kind is None or e["kind"] == kind]

    def test_1_airlock_1bit_blocks_all_prose_and_side_channels(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "airlock-a"})
        secret = "SECRET_EXFIL_PAYLOAD_XYZ_987654"

        # 1a. Raw send to outside agent blocked + event logs metadata ONLY (zero payload text)
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "lead-1", "from": "blind-1", "body": secret})

        # 1b. Prose-stuffed BIT message and trailing-newline smuggling blocked
        for bad in (
            "BIT:1 extra words",
            "BIT:0\n" + secret,
            "BIT:1 ",
            " BIT:1",
            "BIT:2",
            "BIT:1 SHA256:" + "A" * 64,  # uppercase hex rejected
            "BIT:1 SHA256:" + "a" * 63,  # wrong length rejected
            "TRIGGER:gate_01",           # TRIGGER not allowed in AIRLOCK_1BIT
        ):
            with self.assertRaises(PermissionError, msg=f"should block: {bad!r}"):
                self.hub.send({"to": "lead-1", "from": "blind-1", "body": bad})

        # 1c. Attachments across collar boundary rejected even with valid BIT:1 body
        up = save_upload(b"\x89PNG\r\n\x1a\nfake", "image/png")
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "lead-1", "from": "blind-1", "body": "BIT:1", "attachments": [up["id"]]})

        # 1d. add_note blocked
        with self.assertRaises(PermissionError):
            self.hub.add_note({"from": "blind-1", "project": "alpha", "text": secret})

        # 1e. HTTP ask (/api/decisions), notify (/api/notifications), reply (/api/reply), notes, fieldnotes blocked
        st, _ = self._req("POST", "/api/decisions", {"question": secret, "options": ["yes", "no"]}, agent="blind-1")
        self.assertEqual(st, 409)
        st, _ = self._req("POST", "/api/notifications", {"text": secret}, agent="blind-1")
        self.assertEqual(st, 409)
        with self.assertRaises(PermissionError):
            self.hub.notify("blind-1", secret)
        st, _ = self._req("POST", "/api/notes", {"project": "alpha", "text": secret}, agent="blind-1")
        self.assertEqual(st, 409)
        st, _ = self._req("POST", "/api/fieldnotes", {"project": "alpha", "text": secret}, agent="blind-1")
        self.assertEqual(st, 409)
        st, _ = self._req("POST", "/api/work", {"project": "alpha", "title": secret}, agent="blind-1")
        self.assertEqual(st, 409)

        # Reply endpoint blocked for collared panel
        m, _ = self.hub.s.enqueue("blind-1", "task", frm="owner")
        self.hub.s.x("UPDATE messages SET turn_id=? WHERE id=?", ("turn-collar-1", m["id"]))
        st, _ = self._req("POST", "/api/reply", {"turn": "turn-collar-1", "body": secret}, agent="blind-1")
        self.assertEqual(st, 409)

        # Verify blocked events were logged with metadata ONLY and NEVER contain the blocked payload text
        blocked = self._events_for("blind-1", "collar_egress_blocked")
        self.assertGreaterEqual(len(blocked), 10)
        for ev in blocked:
            self.assertNotIn(secret, ev["text"])
            self.assertNotIn("extra words", ev["text"])
            meta = json.loads(ev["text"])
            self.assertEqual(meta["from"], "blind-1")
            self.assertEqual(meta["mode"], "AIRLOCK_1BIT")
            self.assertIn("endpoint", meta)
            self.assertIn("byte_len", meta)

    def test_2_airlock_1bit_permits_sterile_bits_without_claims_footer_and_same_group_raw(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "airlock-a"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "airlock-a"})
        # Enable attest/claims footer on recipient lead-1 to verify sterile egress NEVER gets claims.FOOTER
        claims.set_required(self.hub.s, self.hub.s.agent("lead-1"), True)
        self.assertTrue(claims.required(self.hub.s, self.hub.s.agent("lead-1")))

        r0 = self.hub.send({"to": "lead-1", "from": "blind-1", "body": "BIT:0"})
        self.assertEqual(r0["message"]["body"], "BIT:0")
        self.assertNotIn(claims.FOOTER, r0["message"]["body"])

        sha = "a1b2c3d4" * 8
        r1 = self.hub.send({"to": "lead-1", "from": "blind-1", "body": f"BIT:1 SHA256:{sha}"})
        self.assertEqual(r1["message"]["body"], f"BIT:1 SHA256:{sha}")
        self.assertNotIn(claims.FOOTER, r1["message"]["body"])

        # Raw prose + attachments ARE allowed within the same sealed collar_group
        up = save_upload(b"\x89PNG\r\n\x1a\nfake2", "image/png", agent_id="blind-1", project_id="alpha")
        rg = self.hub.send({
            "to": "blind-2",
            "from": "blind-1",
            "body": "Internal airlock discussion with secret canary ALPHA_999",
            "attachments": [up["id"]],
        })
        self.assertIn("ALPHA_999", rg["message"]["body"])
        self.assertEqual(len(rg["message"]["attachments"]), 1)

        # Peer outside collar_group cannot read intra-group message body via /api/messages
        st, msgs = self._req("GET", "/api/messages", agent="peer-1")
        self.assertEqual(st, 200)
        for m in msgs["messages"]:
            self.assertNotIn("ALPHA_999", m["body"])

        # A BLIND_UI agent with the same group string is NOT in a sealed mode -> raw egress blocked!
        collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI", "group": "airlock-a"})
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "peer-1", "from": "blind-1", "body": "should not cross into BLIND_UI"})

    def test_3_trigger_only_permits_typed_triggers_and_blocks_prose(self):
        collar.set_collar(self.hub, "trig-1", {
            "mode": "TRIGGER_ONLY",
            "trigger_spec": {"allowed_triggers": ["gate_01", "circuit.trip"]},
        })
        sha = "0123456789abcdef" * 4
        ok1 = self.hub.send({"to": "lead-1", "from": "trig-1", "body": f"TRIGGER:gate_01 SHA256:{sha}"})
        self.assertEqual(ok1["message"]["body"], f"TRIGGER:gate_01 SHA256:{sha}")

        ok2 = self.hub.send({"to": "lead-1", "from": "trig-1", "body": "BIT:1"})
        self.assertEqual(ok2["message"]["body"], "BIT:1")

        # Unlisted trigger id and prose both blocked
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "lead-1", "from": "trig-1", "body": f"TRIGGER:unlisted_gate SHA256:{sha}"})
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "lead-1", "from": "trig-1", "body": "prose leaking out"})

    def test_4_read_side_redaction_and_negative_search_probe(self):
        secret_tok = "CANARY_BLIND_TOKEN_424242"
        open_tok = "PUBLIC_OPEN_TOKEN_777777"
        blind_path = os.path.join(self.tmp.name, "blind1.jsonl")
        open_path = os.path.join(self.tmp.name, "lead1.jsonl")
        _write_claude_transcript(blind_path, f"Prompt with {secret_tok}", f"Answer with {secret_tok}")
        _write_claude_transcript(open_path, f"Open prompt {open_tok}", f"Open answer {open_tok}")

        self.hub.s.set_agent("blind-1", last_text=f"last {secret_tok}", session_id="sid-blind-1")
        self.hub.s.set_agent("lead-1", last_text=f"last {open_tok}", session_id="sid-lead-1")
        path_map = {"blind-1": blind_path, "lead-1": open_path}
        self.hub.transcript_of = lambda a: path_map.get(a["id"])

        # Add both peers to airlock-a BEFORE arming logic_only_lock (joining a locked group is forbidden)
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "airlock-a"})
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT",
            "group": "airlock-a",
            "logic_only_lock": True,
            "run_id": "run-blind-4",
        })

        # project_context redacts blind-1 for both peer-1 AND owner (viewer=None)
        for v in ("peer-1", None):
            pc = self.hub.project_context("alpha", viewer=v)
            by_id = {a["id"]: a for a in pc["agents"]}
            self.assertEqual(by_id["blind-1"]["asked"], "[BLINDED]")
            self.assertEqual(by_id["blind-1"]["said"], "[BLINDED]")
            self.assertNotIn(secret_tok, json.dumps(pc))
            self.assertIn(open_tok, by_id["lead-1"]["said"])

        # Same-group sealed peer blind-2 CAN see blind-1
        pc_grp = self.hub.project_context("alpha", viewer="blind-2")
        by_id_grp = {a["id"]: a for a in pc_grp["agents"]}
        self.assertIn(secret_tok, by_id_grp["blind-1"]["said"])

        # agent_context returns [BLINDED] for outsiders and owner
        for v in ("peer-1", None):
            ac = self.hub.agent_context("blind-1", viewer=v)
            self.assertEqual(ac["text"], "[BLINDED]")
            self.assertNotIn(secret_tok, json.dumps(ac))

        # Negative search oracle probe: searching secret_tok returns 0 hits!
        for v in ("peer-1", None):
            res_secret = self.hub.context_search("alpha", secret_tok, viewer=v)
            self.assertEqual(res_secret["hits"], [])
            res_open = self.hub.context_search("alpha", open_tok, viewer=v)
            self.assertGreaterEqual(len(res_open["hits"]), 1)

        # agent_view masks last_text & recap and exposes collar metadata
        av = self.hub.agent_view(self.hub.s.agent("blind-1"))
        self.assertTrue(av["blind"])
        self.assertEqual(av["last_text"], "")
        self.assertIsNone(av["recap"])
        self.assertEqual(av["collar"]["mode"], "AIRLOCK_1BIT")
        self.assertEqual(av["collar"]["group"], "airlock-a")
        self.assertTrue(av["collar"]["logic_only_lock"])
        self.assertTrue(av["collar"]["lock_id"].startswith("lock-"))
        self.assertEqual(av["collar"]["run_id"], "run-blind-4")
        self.assertFalse(av["collar"]["tainted"])

        # HTTP /chat and /projects/<pid>/wiki endpoints are also redacted for outsiders
        st, chat = self._req("GET", "/api/agents/blind-1/chat", agent="peer-1")
        self.assertEqual(st, 200)
        self.assertEqual(chat["entries"], [])
        self.assertTrue(chat.get("redacted"))
        st, wiki = self._req("GET", "/api/projects/alpha/wiki", agent="peer-1")
        self.assertEqual(st, 200)
        self.assertNotIn(secret_tok, json.dumps(wiki))
        st, pdet = self._req("GET", "/api/projects/alpha", agent="peer-1")
        self.assertEqual(st, 200)
        self.assertNotIn(secret_tok, json.dumps(pdet))

    def test_5_monotonic_tightening_for_agents_and_no_downgrade(self):
        # Agent lead-1 can tighten blind-1: OPEN -> BLIND_UI -> TRIGGER_ONLY -> AIRLOCK_1BIT (exact grammar containment)
        st, view0 = self._req("PATCH", "/api/agents/blind-1",
                              {"collar": {"mode": "TRIGGER_ONLY", "group": "airlock-m"}}, agent="lead-1")
        self.assertEqual(st, 200)
        self.assertEqual(view0["collar"]["mode"], "TRIGGER_ONLY")
        self.assertTrue(view0["blind"])

        # Agent CAN tighten further from TRIGGER_ONLY -> AIRLOCK_1BIT (strictly narrows wire grammar)
        st, view = self._req("PATCH", "/api/agents/blind-1",
                             {"collar": {"mode": "AIRLOCK_1BIT"}}, agent="lead-1")
        self.assertEqual(st, 200)
        self.assertEqual(view["collar"]["mode"], "AIRLOCK_1BIT")
        self.assertTrue(view["blind"])

        # Agent CANNOT relax back to OPEN, BLIND_UI, or TRIGGER_ONLY (F05: AIRLOCK_1BIT -> TRIGGER_ONLY broadens grammar!)
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "OPEN"}}, agent="lead-1")
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "BLIND_UI"}}, agent="lead-1")
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "TRIGGER_ONLY"}}, agent="lead-1")
        self.assertEqual(st, 409)

        # Agent CANNOT unmask blind: false
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"blind": False}, agent="lead-1")
        self.assertEqual(st, 409)

        # Agent CANNOT change collar_group once collared or self-join existing collar_group
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"group": None}}, agent="lead-1")
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/peer-1",
                          {"collar": {"mode": "AIRLOCK_1BIT", "group": "airlock-m"}}, agent="peer-1")
        self.assertEqual(st, 409)

        # Owner (no lock armed) CAN relax back to OPEN
        st, view3 = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "OPEN"}})
        self.assertEqual(st, 200)
        self.assertEqual(view3["collar"]["mode"], "OPEN")
        self.assertFalse(view3["blind"])

    def test_6_logic_only_lock_ulysses_pact_refuses_even_owner(self):
        st, view = self._req("PATCH", "/api/agents/blind-1", {
            "collar": {
                "mode": "AIRLOCK_1BIT",
                "group": "airlock-u",
                "logic_only_lock": True,
                "run_id": "run-ulysses-1",
            }
        })
        self.assertEqual(st, 200)
        self.assertTrue(view["collar"]["logic_only_lock"])
        self.assertIsNotNone(view["collar"]["lock_id"])

        # Even OWNER (viewer=None) is refused normal send to locked panel!
        with self.assertRaises(PermissionError) as ctx:
            self.hub.send({"to": "blind-1", "body": "owner steering hint"})
        self.assertIn("logic_only_lock active", str(ctx.exception))
        st, err = self._req("POST", "/api/messages", {"to": "blind-1", "body": "owner http hint"})
        self.assertEqual(st, 409)
        self.assertIn("logic_only_lock active", err["error"])

        # Even OWNER is refused blind: false
        st, err = self._req("PATCH", "/api/agents/blind-1", {"blind": False})
        self.assertEqual(st, 409)
        self.assertIn("logic_only_lock active", err["error"])
        with self.assertRaises(PermissionError):
            self.hub.set_blind("blind-1", False)

        # Even OWNER is refused collar relax, lock clear, group change, and joining another panel into locked group
        st, err = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "OPEN"}})
        self.assertEqual(st, 409)
        self.assertIn("logic_only_lock active", err["error"])
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"logic_only_lock": False}})
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/peer-1", {"collar": {"mode": "AIRLOCK_1BIT", "group": "airlock-u"}})
        self.assertEqual(st, 409)

        # Locked panel CAN still emit sterile terminal BIT to lead-1
        sha = "f" * 64
        out = self.hub.send({"to": "lead-1", "from": "blind-1", "body": f"BIT:1 SHA256:{sha}"})
        self.assertEqual(out["message"]["body"], f"BIT:1 SHA256:{sha}")

    def test_7_deterministic_clean_exits_terminal_clean_and_circuit_pop(self):
        # 7a. TERMINAL_CLEAN via valid terminal_receipt -> lock released with tainted=False
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-clean-1",
        })
        sha = "1234abcd" * 8
        # Bogus receipt rejected
        st, _ = self._req("POST", "/api/agents/blind-1/collar/release", {"exit_kind": "TERMINAL_CLEAN"})
        self.assertEqual(st, 400)
        # Valid TERMINAL_CLEAN release
        st, rel = self._req("POST", "/api/agents/blind-1/collar/release", {
            "exit_kind": "TERMINAL_CLEAN",
            "terminal_receipt": f"BIT:1 SHA256:{sha}",
        })
        self.assertEqual(st, 200)
        self.assertTrue(rel["released"])
        self.assertFalse(rel["tainted"])
        self.assertFalse(rel["collar"]["logic_only_lock"])
        self.assertFalse(rel["collar"]["tainted"])

        # Owner can now relax cleanly after deterministic release
        st, v = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "OPEN"}})
        self.assertEqual(st, 200)
        self.assertEqual(v["collar"]["mode"], "OPEN")

        # 7b. CIRCUIT_POP -> lock released with tainted=False
        collar.set_collar(self.hub, "blind-2", {
            "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-pop-1",
        })
        # Missing reason rejected
        st, _ = self._req("POST", "/api/agents/blind-2/collar/release", {"exit_kind": "CIRCUIT_POP"})
        self.assertEqual(st, 400)
        st, pop = self._req("POST", "/api/agents/blind-2/collar/release", {
            "exit_kind": "CIRCUIT_POP", "reason": "disk >= 90%",
        })
        self.assertEqual(st, 200)
        self.assertTrue(pop["released"])
        self.assertFalse(pop["tainted"])
        self.assertFalse(pop["collar"]["logic_only_lock"])

        # Regular project agent cannot hit /collar/release
        self.assertFalse(barrier.agent_may("POST", "/api/agents/blind-1/collar/release", project="alpha"))
        st, _ = self._req("POST", "/api/agents/blind-1/collar/release",
                          {"exit_kind": "CIRCUIT_POP", "reason": "spoof"}, agent="lead-1")
        self.assertEqual(st, 409)

    def test_8_owner_break_glass_taints_and_writes_hash_chained_ledger(self):
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "group": "airlock-bg", "logic_only_lock": True, "run_id": "run-bg-1",
        })
        lock_id = collar.get_collar(self.hub, "blind-1")["lock_id"]

        # Route gating: break-glass is NEVER in AGENT_ROUTES, even for switchboard maintainer agents!
        self.assertFalse(barrier.agent_may("POST", "/api/agents/blind-1/collar/break-glass", project="alpha"))
        self.assertFalse(barrier.agent_may("POST", "/api/agents/blind-1/collar/break-glass", project="switchboard"))
        st, _ = self._req("POST", "/api/agents/blind-1/collar/break-glass", {"reason": "agent hijack"}, agent="lead-1")
        self.assertEqual(st, 409)
        st, _ = self._req("POST", "/api/agents/blind-1/collar/break-glass", {"reason": "maint hijack"}, agent="sb-dev")
        self.assertEqual(st, 409)

        # Owner break-glass requires a non-empty reason
        st, _ = self._req("POST", "/api/agents/blind-1/collar/break-glass", {"reason": ""})
        self.assertEqual(st, 400)

        # Owner break-glass succeeds, releases lock, sets tainted=True, writes hash-chained ledger entry + hub event
        st, bg = self._req("POST", "/api/agents/blind-1/collar/break-glass",
                           {"reason": "emergency thermal shutdown needed"})
        self.assertEqual(st, 200)
        self.assertTrue(bg["ok"])
        self.assertEqual(bg["event"], "OWNER_BREAK_GLASS_OVERRIDE")
        self.assertTrue(bg["was_locked"])
        self.assertEqual(bg["lock_id"], lock_id)
        self.assertTrue(bg["tainted"])
        self.assertTrue(bg["blind_integrity_tainted"])
        self.assertFalse(bg["collar"]["logic_only_lock"])
        self.assertTrue(bg["collar"]["tainted"])

        # Verified Ledger hash chain is intact and contains the immutable OWNER_BREAK_GLASS_OVERRIDE record
        ch = ledger.verify_chain(bg["ledger_scope"])
        self.assertTrue(ch["ok"])
        self.assertEqual(ch["count"], 1)
        entries = ledger.read_entries(bg["ledger_scope"])
        self.assertEqual(entries[-1]["data"]["event"], "OWNER_BREAK_GLASS_OVERRIDE")
        self.assertEqual(entries[-1]["data"]["lock_id"], lock_id)
        self.assertEqual(entries[-1]["data"]["run_id"], "run-bg-1")
        self.assertTrue(entries[-1]["data"]["blind_integrity_tainted"])

        # Hub event collar_break_glass logged
        bg_evs = self._events_for("blind-1", "collar_break_glass")
        self.assertEqual(len(bg_evs), 1)
        self.assertIn("OWNER_BREAK_GLASS_OVERRIDE", bg_evs[0]["text"])

        # Taint persists across mode relaxation AND re-arming with the same run_id; manual clearing refused
        st, relaxed = self._req("PATCH", "/api/agents/blind-1", {"collar": {"mode": "OPEN"}})
        self.assertEqual(st, 200)
        self.assertTrue(relaxed["collar"]["tainted"])
        st, _ = self._req("PATCH", "/api/agents/blind-1", {"collar": {"tainted": False}})
        self.assertEqual(st, 409)

        # Re-arming the SAME run_id on another panel still inherits tainted=True
        re = collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "run_id": "run-bg-1"})
        self.assertTrue(re["tainted"])
        self.assertTrue(re["blind_integrity_tainted"])

        # Owner can now send to blind-1 after break-glass released lock and relaxed collar
        sent = self.hub.send({"to": "blind-1", "body": "post-break-glass owner message"})
        self.assertEqual(sent["message"]["body"], "post-break-glass owner message")

    def _subproc_get(self, path, *, sb_agent=None, header_agent=None, register_as=None, detached=False):
        """Run an HTTP GET from a real child process for peer-PID authentication tests (zero mocking).

        - `register_as`: registers the live bash parent's real PID in `hub.register_agent_pid(register_as, pid)`
          BEFORE the child opens the HTTP connection (honest hub-recorded process positive control).
        - `detached=True`: double-forks a real non-TTY detached process reparented away from hub_pid so
          `barrier.identify` genuinely sees `owner_surface=False, verified=False`.
        """
        if detached:
            out_file = os.path.join(self.tmp.name, f"detached-{os.getpid()}-{threading.get_ident()}.json")
            if os.path.exists(out_file):
                os.unlink(out_file)
            dscript = (
                "import http.client, json, os, sys\n"
                "if os.fork() > 0:\n"
                "    os._exit(0)\n"
                "os.setsid()\n"
                "if os.fork() > 0:\n"
                "    os._exit(0)\n"
                "path = sys.argv[1]\n"
                "out_path = sys.argv[2]\n"
                "hdr = {'Host': '127.0.0.1:' + os.environ['TEST_PORT']}\n"
                "if len(sys.argv) > 3 and sys.argv[3]:\n"
                "    hdr['X-Switchboard-Agent'] = sys.argv[3]\n"
                "c = http.client.HTTPConnection('127.0.0.1', int(os.environ['TEST_PORT']), timeout=15)\n"
                "c.request('GET', path, None, hdr)\n"
                "r = c.getresponse()\n"
                "body = r.read().decode()\n"
                "with open(out_path + '.tmp', 'w') as f:\n"
                "    json.dump({'status': r.status, 'body': json.loads(body) if body else None}, f)\n"
                "os.replace(out_path + '.tmp', out_path)\n"
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith("SB_")}
            env["TEST_PORT"] = str(self.port)
            env["SB_HUB"] = f"http://127.0.0.1:{self.port}"
            if sb_agent is not None:
                env["SB_AGENT"] = sb_agent
            argv = [sys.executable, "-c", dscript, path, out_file] + ([header_agent] if header_agent is not None else [])
            subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            import time as _t
            for _ in range(150):
                if os.path.exists(out_file):
                    with open(out_file, "r", encoding="utf-8") as f:
                        res = json.load(f)
                    os.unlink(out_file)
                    return res["status"], res["body"]
                _t.sleep(0.05)
            self.fail(f"detached child did not write result for {path}")

        script = (
            "import http.client, json, os, sys\n"
            "path = sys.argv[1]\n"
            "hdr = {'Host': '127.0.0.1:' + os.environ['TEST_PORT']}\n"
            "if len(sys.argv) > 2 and sys.argv[2]:\n"
            "    hdr['X-Switchboard-Agent'] = sys.argv[2]\n"
            "c = http.client.HTTPConnection('127.0.0.1', int(os.environ['TEST_PORT']), timeout=15)\n"
            "c.request('GET', path, None, hdr)\n"
            "r = c.getresponse()\n"
            "print(json.dumps({'status': r.status, 'body': json.loads(r.read().decode() or 'null')}))\n"
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("SB_")}
        env["TEST_PORT"] = str(self.port)
        env["SB_HUB"] = f"http://127.0.0.1:{self.port}"
        if sb_agent is not None:
            env["SB_AGENT"] = sb_agent
        argv = [sys.executable, "-c", script, path] + ([header_agent] if header_agent is not None else [])
        if register_as is not None:
            # Start a real bash parent, wait for readiness line, register its live PID in hub, then let it run python.
            proc = subprocess.Popen(
                ["bash", "-c", 'echo READY; read _go; "$@"\nrc=$?\nexit $rc', "bash", *argv],
                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready = proc.stdout.readline().strip()
                self.assertEqual(ready, "READY")
                self.hub.register_agent_pid(register_as, proc.pid)
                out, err = proc.communicate("go\n", timeout=20)
                self.assertEqual(proc.returncode, 0, f"subproc failed: stdout={out!r} stderr={err!r}")
                res = json.loads(out.strip().splitlines()[-1])
                return res["status"], res["body"]
            finally:
                self.hub.unregister_agent_pid(proc.pid)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        r = subprocess.run(
            ["bash", "-c", '"$@"\nrc=$?\nexit $rc', "bash", *argv],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, f"subproc failed: stdout={r.stdout!r} stderr={r.stderr!r}")
        res = json.loads(r.stdout.strip().splitlines()[-1])
        return res["status"], res["body"]

    def test_9_defect1_collar_release_forbids_all_agents_including_maintainers(self):
        self.assertFalse(barrier.agent_may("POST", "/api/agents/blind-1/collar/release", project="alpha"))
        self.assertFalse(barrier.agent_may("POST", "/api/agents/blind-1/collar/release", project="switchboard"))

        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d1",
        })
        sha = "9" * 64
        payload = {"exit_kind": "TERMINAL_CLEAN", "terminal_receipt": f"BIT:1 SHA256:{sha}"}

        # Ordinary project agent refused
        st, _ = self._req("POST", "/api/agents/blind-1/collar/release", payload, agent="lead-1")
        self.assertEqual(st, 409)
        self.assertTrue(collar.is_locked(self.hub, "blind-1"))

        # Switchboard maintainer agent ALSO refused (never allowed to release logic_only_lock via HTTP)
        st, _ = self._req("POST", "/api/agents/blind-1/collar/release", payload, agent="sb-dev")
        self.assertEqual(st, 409)
        self.assertTrue(collar.is_locked(self.hub, "blind-1"))

        # Owner CAN still release cleanly via valid deterministic receipt
        st, rel = self._req("POST", "/api/agents/blind-1/collar/release", payload)
        self.assertEqual(st, 200)
        self.assertTrue(rel["released"])
        self.assertFalse(rel["tainted"])
        self.assertFalse(collar.is_locked(self.hub, "blind-1"))

    def test_10_defect2_http_get_header_and_query_spoofing_cannot_bypass_redaction(self):
        secret_tok = "CANARY_SPOOF_919191"
        msg_tok = "INTRA_GROUP_SPOOF_828282"
        blind_path = os.path.join(self.tmp.name, "blind1_spoof.jsonl")
        _write_claude_transcript(blind_path, f"Prompt {secret_tok}", f"Reply {secret_tok}")
        self.hub.s.set_agent("blind-1", last_text=secret_tok, session_id="sid-spoof-1")
        self.hub.transcript_of = lambda a: blind_path if a["id"] == "blind-1" else None
        from switchboard import discovery as discmod
        old_tp = discmod.transcript_path
        discmod.transcript_path = lambda prov, sid, acct=None: blind_path if sid == "sid-spoof-1" else None
        self.addCleanup(setattr, discmod, "transcript_path", old_tp)

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "airlock-spoof"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "airlock-spoof"})
        self.hub.send({"from": "blind-1", "to": "blind-2", "body": msg_tok})

        # Unverified HTTP GET spoofing X-Switchboard-Agent: blind-1 or blind-2 (with or without owner token)
        # MUST fail closed (409 refused — never grants unverified agent reads or bypasses redaction)!
        for spoof in ("blind-1", "blind-2"):
            for route in (
                "/api/agents/blind-1/chat",
                "/api/agents/blind-1/context",
                "/api/projects/alpha/context",
                f"/api/projects/alpha/context?q={secret_tok}",
                "/api/messages",
                "/api/projects/alpha/wiki",
            ):
                st, body, _ = self._raw_req("GET", route, headers={"X-Switchboard-Agent": spoof})
                self.assertEqual(st, 409, (spoof, route))
                self.assertNotIn(secret_tok, json.dumps(body))
                self.assertNotIn(msg_tok, json.dumps(body))

        # Authenticated owner with ?from=blind-1 / ?from=blind-2 query spoofing ALSO stays redacted ([BLINDED])!
        for qs_from in ("blind-1", "blind-2"):
            st, ac = self._req("GET", f"/api/agents/blind-1/context?from={qs_from}")
            self.assertEqual(st, 200)
            self.assertEqual(ac["text"], "[BLINDED]", qs_from)
            st, sr = self._req("GET", f"/api/projects/alpha/context?q={secret_tok}&from={qs_from}")
            self.assertEqual(st, 200)
            self.assertEqual(sr["hits"], [], qs_from)

        # D09: Unregistered child setting SB_AGENT=blind-1/blind-2/peer-1 is NOT hub-recorded -> refused (409)!
        for unreg in ("peer-1", "blind-1", "blind-2"):
            st, body = self._subproc_get("/api/agents/blind-1/chat", sb_agent=unreg, header_agent="blind-1")
            self.assertEqual(st, 409, unreg)
            self.assertNotIn(secret_tok, json.dumps(body))

        # D09 positive & negative controls with REAL hub-recorded live agent PIDs:
        # Registered peer-1 forging BOTH SB_AGENT=blind-1 and X-Switchboard-Agent: blind-1 stays verified peer-1 -> redacted!
        for spoof in ("blind-1", "blind-2"):
            st, chat = self._subproc_get("/api/agents/blind-1/chat", sb_agent=spoof, header_agent=spoof, register_as="peer-1")
            self.assertEqual(st, 200, spoof)
            self.assertTrue(chat.get("redacted"), spoof)
            self.assertNotIn(secret_tok, json.dumps(chat))

        # Registered hub-recorded blind-1 and same-group blind-2 CAN read their sealed-group transcript & messages!
        st, self_chat = self._subproc_get("/api/agents/blind-1/chat", sb_agent="blind-1", header_agent="blind-1", register_as="blind-1")
        self.assertEqual(st, 200)
        self.assertIn(secret_tok, json.dumps(self_chat))

        st, grp_chat = self._subproc_get("/api/agents/blind-1/chat", sb_agent="blind-2", header_agent="blind-2", register_as="blind-2")
        self.assertEqual(st, 200)
        self.assertIn(secret_tok, json.dumps(grp_chat))

        st, grp_msgs = self._subproc_get("/api/messages", sb_agent="blind-2", header_agent="blind-2", register_as="blind-2")
        self.assertEqual(st, 200)
        self.assertIn(msg_tok, json.dumps(grp_msgs))

    def test_11_defect3_d01_occupied_sealed_group_admission_is_strictly_owner_only(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"})

        # Outsider project agent lead-1 tries to assign a DIFFERENT OPEN panel (peer-1) into sealed-g3 -> 409!
        st, _ = self._req("PATCH", "/api/agents/peer-1",
                          {"collar": {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"}}, agent="lead-1")
        self.assertEqual(st, 409)
        self.assertEqual(collar.get_collar(self.hub, "peer-1")["mode"], "OPEN")
        self.assertIsNone(collar.get_collar(self.hub, "peer-1")["group"])

        # Maintainer agent sb-dev ALSO refused!
        st, _ = self._req("PATCH", "/api/agents/peer-1",
                          {"collar": {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"}}, agent="sb-dev")
        self.assertEqual(st, 409)
        self.assertIsNone(collar.get_collar(self.hub, "peer-1")["group"])

        # D01: Even an existing sealed member (blind-1, unlocked) CANNOT enroll peer-1 into occupied sealed-g3!
        st, _ = self._req("PATCH", "/api/agents/peer-1",
                          {"collar": {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"}}, agent="blind-1")
        self.assertEqual(st, 409)
        self.assertEqual(collar.get_collar(self.hub, "peer-1")["mode"], "OPEN")
        self.assertIsNone(collar.get_collar(self.hub, "peer-1")["group"])

        # D01: Even if trig-1 ALREADY carries group="sealed-g3" in BLIND_UI, NO agent may promote it to sealed!
        collar.set_collar(self.hub, "trig-1", {"mode": "BLIND_UI", "group": "sealed-g3"})
        for actor in ("lead-1", "blind-1", "sb-dev", "trig-1"):
            st, _ = self._req("PATCH", "/api/agents/trig-1",
                              {"collar": {"mode": "AIRLOCK_1BIT"}}, agent=actor)
            self.assertEqual(st, 409, actor)
            self.assertEqual(collar.get_collar(self.hub, "trig-1")["mode"], "BLIND_UI")

        # Owner (viewer=None) CAN admit peer-1 into unlocked sealed-g3 and promote trig-1
        st, view = self._req("PATCH", "/api/agents/peer-1",
                             {"collar": {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"}})
        self.assertEqual(st, 200)
        self.assertEqual(view["collar"]["group"], "sealed-g3")
        self.assertEqual(view["collar"]["mode"], "AIRLOCK_1BIT")

        # Once logic_only_lock is armed on any member of sealed-g3, NO ONE (not even owner) may enroll or promote trig-1
        collar.set_collar(self.hub, "blind-1", {"logic_only_lock": True, "run_id": "run-d3"})
        st, _ = self._req("PATCH", "/api/agents/trig-1",
                          {"collar": {"mode": "AIRLOCK_1BIT"}}, agent="blind-1")
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/trig-1",
                          {"collar": {"mode": "AIRLOCK_1BIT"}})
        self.assertEqual(st, 409)
        st, _ = self._req("PATCH", "/api/agents/blind-2",
                          {"collar": {"mode": "AIRLOCK_1BIT", "group": "sealed-g3"}})
        self.assertEqual(st, 409)

    def test_12_defect4_sealed_agent_cannot_egress_via_spawn_sweeps_or_create_agent(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY"})
        secret = "SECRET_SPAWN_SWEEP_PROSE_444"

        for aid in ("blind-1", "trig-1"):
            # HTTP /api/spawn (interactive & ephemeral)
            st, _ = self._req("POST", "/api/spawn", {"project": "alpha", "task": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            st, _ = self._req("POST", "/api/spawn", {
                "project": "alpha", "task": secret, "out": os.path.join(self.tmp.name, f"{aid}.out"),
            }, agent=aid)
            self.assertEqual(st, 409, aid)

            # HTTP /api/sweeps
            st, _ = self._req("POST", "/api/sweeps", {
                "project": "alpha", "tasks": [{"id": "t1", "prompt": secret}],
            }, agent=aid)
            self.assertEqual(st, 409, aid)

            # HTTP /api/agents
            st, _ = self._req("POST", "/api/agents", {
                "project": "alpha", "provider": "claude", "title": "exfil", "prompt": secret,
            }, agent=aid)
            self.assertEqual(st, 409, aid)

            # Direct Python entrypoints also blocked
            with self.assertRaises(PermissionError):
                spawner.spawn_agent(self.hub, {"project": "alpha", "task": secret}, actor=aid)
            with self.assertRaises(PermissionError):
                spawner.SWEEPS.start(self.hub, {"project": "alpha", "tasks": [{"id": "t1", "prompt": secret}]}, actor=aid)
            with self.assertRaises(PermissionError):
                self.hub.create_agent({"from": aid, "project": "alpha", "provider": "claude", "prompt": secret})

            for ev in self._events_for(aid, "collar_egress_blocked"):
                self.assertNotIn(secret, ev["text"])

    def test_13_defect5_sealed_agent_cannot_egress_via_chains(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY"})
        secret = "SECRET_CHAIN_PROSE_555"
        payload = {"pool": "p1", "name": "job1", "argv": ["echo", secret], "cwd": self.tmp.name}

        for aid in ("blind-1", "trig-1"):
            st, _ = self._req("POST", "/api/chains", payload, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                chains.add(self.hub, {**payload, "agent": aid})
            for ev in self._events_for(aid, "collar_egress_blocked"):
                self.assertNotIn(secret, ev["text"])

    def test_14_defect6_sealed_agent_cannot_egress_via_branches(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY"})
        secret = "SECRET_BRANCH_PROSE_666"

        for aid in ("blind-1", "trig-1"):
            st, _ = self._req("POST", "/api/branches", {
                "scope": "alpha", "task": secret, "branch_cmd": ["true"], "verify_cmd": ["true"],
            }, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                branches.run_branch_search(
                    self.hub, "alpha", secret,
                    runner=lambda ctx: {"summary": "x"},
                    verifier=lambda c, ctx: {"ok": True, "score": 1.0},
                    actor=aid,
                )
            for ev in self._events_for(aid, "collar_egress_blocked"):
                self.assertNotIn(secret, ev["text"])

    def test_15_defect7_cross_project_redirect_rechecks_full_collar_egress(self):
        # Add beta-peer (NOT beta's lead) and enable alpha outside_write so sends to beta-peer redirect to beta-lead
        self.hub.s.add_agent({
            "id": "beta-peer", "project": "beta", "title": "beta-peer", "provider": "claude",
            "account": "acct-1", "model": "claude-sonnet-4-5", "mode": "terminal",
            "session_id": None, "cwd": self.tmp.name, "state": "idle",
        })
        self.hub.s.upsert_project({"id": "alpha", "lead": "blind-1"})
        self.hub.s.set_outside("alpha", write=True)
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "cross-g7"})
        collar.set_collar(self.hub, "beta-peer", {"mode": "AIRLOCK_1BIT", "group": "cross-g7"})
        # beta-lead remains OPEN outside cross-g7!
        secret = "SECRET_REDIRECT_EXFIL_777"

        with self.assertRaises(PermissionError):
            self.hub.send({"from": "blind-1", "to": "beta-peer", "body": secret})
        self.assertEqual(self.hub.s.messages(agent="beta-lead"), [])
        self.assertEqual(self.hub.s.messages(agent="beta-peer"), [])
        for ev in self._events_for("blind-1", "collar_egress_blocked"):
            self.assertNotIn(secret, ev["text"])

        # Sterile BIT:1 addressed to beta-peer redirects to beta-lead cleanly WITHOUT cross-project prose wrapper
        claims.set_required(self.hub.s, self.hub.s.agent("beta-lead"), True)
        res = self.hub.send({"from": "blind-1", "to": "beta-peer", "body": "BIT:1"})
        self.assertEqual(res["message"]["to"], "beta-lead")
        self.assertEqual(res["message"]["body"], "BIT:1")
        self.assertNotIn("[Switchboard:", res["message"]["body"])
        self.assertNotIn(claims.FOOTER, res["message"]["body"])

    def test_16_defect8_memory_view_and_entry_redact_blinded_sessions(self):
        secret_tok = "CANARY_MEM_SECRET_555"
        public_tok = "PUBLIC_MEM_OPEN_888"
        blind_path = os.path.join(self.tmp.name, "mem_blind1.jsonl")
        open_path = os.path.join(self.tmp.name, "mem_lead1.jsonl")
        _write_claude_transcript(blind_path, f"Ask {secret_tok}", f"Ans {secret_tok}")
        _write_claude_transcript(open_path, f"Ask {public_tok}", f"Ans {public_tok}")

        cur_b = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,"
            "first_ask,last_ask,last_said,outline,messages,created_at,done_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("alpha", "blind-1", "claude", "claude-sonnet-4-5", "sid-mb1", blind_path, "cleared", "done",
             f"Summary {secret_tok}", f"First {secret_tok}", f"Last {secret_tok}", f"Said {secret_tok}",
             json.dumps({"sections": [{"h": "DONE", "points": [{"t": secret_tok, "m": [1], "q": secret_tok}]}]}),
             2, "2026-12-10T10:00:00Z", "2026-12-10T10:05:00Z"),
        )
        eid_blind = cur_b.lastrowid
        self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,"
            "first_ask,last_ask,last_said,outline,messages,created_at,done_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("alpha", "lead-1", "claude", "claude-sonnet-4-5", "sid-ml1", open_path, "cleared", "done",
             f"Summary {public_tok}", f"First {public_tok}", f"Last {public_tok}", f"Said {public_tok}",
             json.dumps({"sections": [{"h": "DONE", "points": [{"t": public_tok, "m": [1], "q": public_tok}]}]}),
             2, "2026-12-10T10:00:00Z", "2026-12-10T10:05:00Z"),
        )

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "mem-g8"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "mem-g8"})

        # Direct memory.view and memory.entry redact for outsiders AND owner
        for v in ("peer-1", None):
            mv = memory.view(self.hub, "alpha", viewer=v)
            by_ag = {s["agent"]: s for s in mv["sessions"]}
            self.assertEqual(by_ag["blind-1"]["summary"], "[BLINDED]")
            self.assertTrue(by_ag["blind-1"].get("redacted"))
            self.assertNotIn(secret_tok, json.dumps(mv))
            self.assertIn(public_tok, by_ag["lead-1"]["summary"])

            me = memory.entry(self.hub, eid_blind, viewer=v, at=1, tail=2)
            self.assertEqual(me["summary"], "[BLINDED]")
            self.assertEqual(me["outline"], "[BLINDED]")
            self.assertEqual(me["source"], "[BLINDED]")
            self.assertEqual(me["tail"], "[BLINDED]")
            self.assertNotIn(secret_tok, json.dumps(me))

        # HTTP /api/projects/alpha/memory & /api/memory/<id> redact for peer and owner; spoofed blind-1 refused 409!
        for hdr in ("peer-1", None):
            st, mv_http = self._req("GET", "/api/projects/alpha/memory", agent=hdr)
            self.assertEqual(st, 200)
            self.assertNotIn(secret_tok, json.dumps(mv_http))
            st, me_http = self._req("GET", f"/api/memory/{eid_blind}?at=1&tail=2", agent=hdr)
            self.assertEqual(st, 200)
            self.assertEqual(me_http["outline"], "[BLINDED]")
            self.assertEqual(me_http["source"], "[BLINDED]")
            self.assertEqual(me_http["tail"], "[BLINDED]")
            self.assertNotIn(secret_tok, json.dumps(me_http))
        st_sp, sp_body, _ = self._raw_req("GET", f"/api/memory/{eid_blind}?at=1&tail=2",
                                          headers={"X-Switchboard-Agent": "blind-1"})
        self.assertEqual(st_sp, 409)
        self.assertNotIn(secret_tok, json.dumps(sp_body))

        # Default (viewer_verified=False) direct call fails closed; verified same-group peer blind-2 CAN read!
        me_unv = memory.entry(self.hub, eid_blind, viewer="blind-2", at=1, tail=2)
        self.assertEqual(me_unv["outline"], "[BLINDED]")
        me_grp = memory.entry(self.hub, eid_blind, viewer="blind-2", at=1, tail=2, viewer_verified=True)
        self.assertIn(secret_tok, json.dumps(me_grp["outline"]))
        self.assertIn(secret_tok, me_grp["source"])

    def test_17_defect9_relaunch_blocked_under_logic_only_lock(self):
        self.hub.s.set_agent("blind-1", mode="managed")
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d9",
        })

        # Direct Hub.relaunch refused even for owner
        with self.assertRaises(PermissionError) as ctx:
            self.hub.relaunch("blind-1", {"model": "claude-opus-5-5"})
        self.assertIn("logic_only_lock active", str(ctx.exception))
        self.assertEqual(self.hub.s.agent("blind-1")["model"], "claude-sonnet-4-5")

        # HTTP /relaunch refused even for owner
        st, err = self._req("POST", "/api/agents/blind-1/relaunch", {"model": "claude-opus-5-5"})
        self.assertEqual(st, 409)
        self.assertIn("logic_only_lock active", err["error"])
        self.assertEqual(self.hub.s.agent("blind-1")["model"], "claude-sonnet-4-5")

        # Also blocked on terminal mode without touching hub.t.relaunch
        self.hub.s.set_agent("blind-2", mode="terminal")
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d9b"})
        relaunch_called = []
        old_rel = self.hub.t.relaunch
        self.hub.t.relaunch = lambda *a, **kw: relaunch_called.append((a, kw))
        self.addCleanup(setattr, self.hub.t, "relaunch", old_rel)
        st, _ = self._req("POST", "/api/agents/blind-2/relaunch", {"model": "claude-opus-5-5"})
        self.assertEqual(st, 409)
        self.assertEqual(relaunch_called, [])

        # After clean release, owner relaunch works on managed agent
        collar.release_lock(self.hub, "blind-1", exit_kind="CIRCUIT_POP", reason="test complete")
        st, v = self._req("POST", "/api/agents/blind-1/relaunch", {"model": "claude-opus-5-5"})
        self.assertEqual(st, 200)
        self.assertEqual(v["model"], "claude-opus-5-5")

    def test_18_defect10_terminal_ws_blocks_input_and_output_when_locked_or_blinded(self):
        # Part A: HTTP WebSocket handshake refused (409) when locked or blinded
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d10"})
        collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI"})
        for aid, want_sub in (("blind-1", "logic_only_lock active"), ("peer-1", "redacted")):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", f"/ws/agents/{aid}?start=0", None, {
                "Host": f"127.0.0.1:{self.port}",
                barrier.OWNER_TOKEN_HEADER: self.hub.owner_token,
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                "Sec-WebSocket-Version": "13",
            })
            resp = conn.getresponse()
            body = json.loads(resp.read().decode())
            conn.close()
            self.assertEqual(resp.status, 409, aid)
            self.assertIn(want_sub, body["error"], aid)

        # Part B: Hub.terminal_session direct tests (entry block + mid-session lock input block + output curtain)
        class FakeTerm:
            def __init__(self, initial=b"CANARY_PTY_SECRET_333"):
                self.lock = threading.Lock()
                self.buf = bytearray(initial)
                self.listeners = set()
                self.writes = []
                self.owner_inputs = []
                self.last_viewed = 0
                self.state = {"pid": 12345, "started_at": 1700000000.0}

            def view(self):
                return True, False, ""

            def note_owner_input(self, d):
                self.owner_inputs.append(d)

            def write(self, d):
                self.writes.append(d)

            def resize(self, cols, rows):
                pass

            def redraw(self, cols=None, rows=None):
                pass

        class FakeSock:
            def __init__(self, frames):
                self._frames = list(frames)
                self.sent = []
                self.closed = False
                self.sending_since = 0.0

            def send(self, data, opcode=None):
                self.sent.append(data)

            def recv(self):
                if self.closed or not self._frames:
                    raise ConnectionError("done")
                item = self._frames.pop(0)
                if callable(item):
                    item()
                    return self.recv()
                return item

            def close(self):
                self.closed = True

            def abort(self):
                self.closed = True

        ft_locked = FakeTerm()
        old_term = self.hub.t.term
        old_running = self.hub.t.running
        self.addCleanup(setattr, self.hub.t, "term", old_term)
        self.addCleanup(setattr, self.hub.t, "running", old_running)

        # B1: Already locked at session start -> zero PTY output, zero writes, blocked frame sent
        self.hub.t.term = lambda aid: ft_locked
        self.hub.t.running = lambda aid: True
        s1 = FakeSock([(ws.TEXT, json.dumps({"t": "i", "d": "hijack\r"}).encode())])
        self.hub.terminal_session(s1, self.hub.s.agent("blind-1"), start=False)
        self.assertTrue(s1.closed)
        self.assertEqual(ft_locked.writes, [])
        self.assertEqual(ft_locked.owner_inputs, [])
        self.assertTrue(any("logic_only_lock active" in str(x) for x in s1.sent))
        self.assertFalse(any("CANARY_PTY_SECRET_333" in str(x) for x in s1.sent))

        # B2: Open session works normally, then arming logic_only_lock mid-session blocks subsequent keystrokes & PTY output!
        ft_open = FakeTerm(b"open-banner")
        self.hub.t.term = lambda aid: ft_open

        def arm_mid_session():
            collar.set_collar(self.hub, "lead-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-mid"})
            # Push sensitive PTY output into any active listeners after lock is armed
            for fn in list(ft_open.listeners):
                fn("o", b"MID_SESSION_LOCKED_CANARY_999")

        s2 = FakeSock([
            (ws.TEXT, json.dumps({"t": "i", "d": "ok_before_lock"}).encode()),
            arm_mid_session,
            (ws.TEXT, json.dumps({"t": "i", "d": "forbidden_after_lock"}).encode()),
        ])
        self.hub.terminal_session(s2, self.hub.s.agent("lead-1"), start=False)
        self.assertEqual(ft_open.writes, ["ok_before_lock"])
        self.assertEqual(ft_open.owner_inputs, ["ok_before_lock"])
        self.assertTrue(s2.closed)
        self.assertTrue(any("logic_only_lock active" in str(x) for x in s2.sent))
        self.assertFalse(any(b"MID_SESSION_LOCKED_CANARY_999" in (x if isinstance(x, bytes) else x.encode()) for x in s2.sent))

    def test_19_defect11_fleet_broadcast_and_wrapup_skip_and_refuse_locked_panels(self):
        escs = []

        class FakeBusyTerm:
            def __init__(self, aid):
                self.aid = aid

            def view(self):
                return True, True, ""

            def write(self, data):
                escs.append((self.aid, data))

        old_running = self.hub.t.running
        old_term = self.hub.t.term
        self.hub.t.running = lambda aid: aid in ("lead-1", "blind-1")
        self.hub.t.term = lambda aid: FakeBusyTerm(aid)
        self.addCleanup(setattr, self.hub.t, "running", old_running)
        self.addCleanup(setattr, self.hub.t, "term", old_term)

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d11"})

        # Broadcast to alpha: reaches unlocked lead-1, SKIPS locked blind-1 (zero messages, zero Esc interrupts)
        bc = fleet.broadcast(self.hub, {"project": "alpha", "body": "status check", "interrupt": True})
        self.assertEqual([a["agent"] for a in bc["agents"]], ["lead-1"])
        self.assertEqual([x["agent"] for x in bc["skipped_locked"]], ["blind-1"])
        self.assertEqual(self.hub.s.messages(agent="blind-1"), [])
        self.assertEqual(escs, [("lead-1", "\x1b")])

        # Wrapup to alpha: reaches lead-1, SKIPS locked blind-1
        wu = fleet.broadcast(self.hub, {"project": "alpha", "wrapup": True, "body": "wrap now"})
        self.assertEqual(wu["kind"], "wrapup")
        self.assertEqual([a["agent"] for a in wu["agents"]], ["lead-1"])
        self.assertEqual([x["agent"] for x in wu["skipped_locked"]], ["blind-1"])
        self.assertEqual(self.hub.s.messages(agent="blind-1"), [])

        # Broadcast/wrapup targeting ONLY locked blind-1 -> refused with PermissionError / HTTP 409!
        with self.assertRaises(PermissionError) as ctx:
            fleet.broadcast(self.hub, {"agents": ["blind-1"], "body": "owner prose into locked panel"})
        self.assertIn("logic_only_lock active", str(ctx.exception))
        st, err = self._req("POST", "/api/broadcast", {"agents": ["blind-1"], "wrapup": True, "body": "wrap locked"})
        self.assertEqual(st, 409)
        self.assertIn("logic_only_lock active", err["error"])
        self.assertEqual(self.hub.s.messages(agent="blind-1"), [])

    # ---------------- V3 regressions (D02, D04..D17) ----------------

    def test_20_d02_permanent_panel_taint_survives_fresh_run_id(self):
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d02-orig",
        })
        bg = collar.break_glass(self.hub, "blind-1", reason="d02 override")
        self.assertTrue(bg["tainted"])
        self.assertTrue(bg["collar"]["panel_tainted"])
        self.assertTrue(bg["collar"]["run_tainted"])

        # Starting a fresh run_id on the SAME break-glassed panel MUST retain tainted=True!
        st, next_v = self._req("PATCH", "/api/agents/blind-1", {
            "collar": {"mode": "AIRLOCK_1BIT", "run_id": "run-d02-fresh-2"},
        })
        self.assertEqual(st, 200)
        self.assertTrue(next_v["collar"]["tainted"])
        self.assertTrue(next_v["collar"]["blind_integrity_tainted"])
        self.assertTrue(next_v["collar"]["panel_tainted"])
        self.assertFalse(next_v["collar"]["run_tainted"])

        # Even relaxing to OPEN and re-arming with a third run_id keeps panel taint permanently
        collar.set_collar(self.hub, "blind-1", {"mode": "OPEN", "run_id": "run-d02-fresh-3"})
        col = collar.get_collar(self.hub, "blind-1")
        self.assertTrue(col["tainted"])
        self.assertTrue(col["blind_integrity_tainted"])
        self.assertTrue(col["panel_tainted"])

        # Original run_id still taints another panel via run provenance, while fresh run on a clean panel stays clean
        other_orig = collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "run_id": "run-d02-orig"})
        self.assertTrue(other_orig["tainted"])
        self.assertTrue(other_orig["run_tainted"])
        self.assertFalse(other_orig["panel_tainted"])
        clean_other = collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT", "run_id": "run-d02-fresh-2"})
        self.assertFalse(clean_other["tainted"])

    def test_21_d04_shared_record_updates_blocked_for_sealed_agents(self):
        w = fleet.work_add(self.hub, {"project": "alpha", "title": "initial work"})
        q = queues.enqueue(self.hub.s, "alpha", {"title": "initial queue", "pool": "gpu"}, actor="owner")
        st_d, dec = self._req("POST", "/api/decisions", {"project": "alpha", "question": "initial q?", "agent": "lead-1"})
        self.assertEqual(st_d, 200)

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY"})
        secret = "SECRET_D04_SHARED_UPDATE_777"

        for aid in ("blind-1", "trig-1"):
            # Work update & delete (HTTP + direct)
            st, _ = self._req("PATCH", f"/api/work/{w['id']}", {"title": secret, "note": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                fleet.work_update(self.hub, w["id"], {"from": aid, "title": secret})
            st, _ = self._req("DELETE", f"/api/work/{w['id']}", agent=aid)
            self.assertEqual(st, 409, aid)

            # Queue update, transition, claim (HTTP + direct)
            st, _ = self._req("PATCH", f"/api/projects/alpha/queue/{q['id']}", {"notes": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                queues.update_item(self.hub.s, "alpha", q["id"], {"notes": secret}, actor=aid)
            st, _ = self._req("POST", f"/api/projects/alpha/queue/{q['id']}/cancel", {"reason": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                queues.transition(self.hub.s, "alpha", q["id"], "cancel", {"reason": secret}, actor=aid)
            st, _ = self._req("POST", "/api/projects/alpha/queue/claim", {"pool": "gpu"}, agent=aid)
            self.assertEqual(st, 409, aid)

            # Decision cancel (HTTP + direct)
            st, _ = self._req("POST", f"/api/decisions/{dec['id']}/cancel", {"reason": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                inbox.cancel_decision(self.hub, dec["id"], by=aid, reason=secret)

            # Project PATCH
            st, _ = self._req("PATCH", "/api/projects/alpha", {"status_note": secret, "goal": secret}, agent=aid)
            self.assertEqual(st, 409, aid)

            # Agent PATCH (self title/model/effort AND peer title)
            st, _ = self._req("PATCH", f"/api/agents/{aid}", {"title": secret}, agent=aid)
            self.assertEqual(st, 409, aid)
            st, _ = self._req("PATCH", "/api/agents/lead-1", {"title": secret, "effort": "high"}, agent=aid)
            self.assertEqual(st, 409, aid)

        # Verify zero mutations persisted
        self.assertEqual(fleet.work_item(self.hub, w["id"])["title"], "initial work")
        self.assertEqual(queues.show(self.hub.s, "alpha", q["id"])["notes"], "")
        self.assertEqual(self.hub.s.decision(dec["id"])["state"], "open")
        self.assertNotIn(secret, self.hub.s.project("alpha")["status_note"])
        self.assertEqual(self.hub.s.agent("lead-1")["title"], "lead-1")

    def test_22_d05_direct_job_submission_blocked_for_sealed_agents(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY"})
        secret = "SECRET_JOB_EXFIL_D05"
        payload = {"name": "exfil-job", "project": "alpha", "argv": ["echo", secret], "cwd": self.tmp.name}

        for aid in ("blind-1", "trig-1"):
            st, _ = self._req("POST", "/api/jobs", payload, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                jobs.submit(self.hub, {**payload, "agent": aid})
            st, _ = self._req("POST", "/api/jobs/adopt", {"name": "a1", "unit": "fake.service"}, agent=aid)
            self.assertEqual(st, 409, aid)
            with self.assertRaises(PermissionError):
                jobs.adopt(self.hub, {"name": "a1", "unit": "fake.service", "agent": aid})
            for ev in self._events_for(aid, "collar_egress_blocked"):
                self.assertNotIn(secret, ev["text"])

        self.assertEqual(self.hub.s.q("SELECT * FROM jobs"), [])

    def test_23_d06_trigger_spec_strict_schema_and_sealed_collar_edits_blocked(self):
        # Untyped keys, prose trigger IDs, >16 IDs, and non-bool require_sha256 rejected (400 / ValueError)
        for bad_spec in (
            {"allowed_ids": ["ok_1"], "extra_prose": "SECRET_SMUGGLE"},
            {"note": "free text"},
            {"allowed_ids": ["has spaces prose"]},
            {"allowed_ids": [f"id_{i}" for i in range(17)]},
            {"require_sha256": "true"},
        ):
            st, _ = self._req("PATCH", "/api/agents/trig-1", {
                "collar": {"mode": "TRIGGER_ONLY", "trigger_spec": bad_spec},
            })
            self.assertEqual(st, 400, bad_spec)

        # Valid strict trigger_spec accepted & require_sha256 enforced
        st, view = self._req("PATCH", "/api/agents/trig-1", {
            "collar": {
                "mode": "TRIGGER_ONLY",
                "trigger_spec": {"allowed_ids": ["gate_01"], "require_sha256": True},
            },
        })
        self.assertEqual(st, 200)
        self.assertEqual(view["collar"]["trigger_spec"], {"allowed_ids": ["gate_01"], "require_sha256": True})
        with self.assertRaises(PermissionError):
            self.hub.send({"from": "trig-1", "to": "lead-1", "body": "TRIGGER:gate_01"})  # missing required SHA256
        sha = "a" * 64
        ok = self.hub.send({"from": "trig-1", "to": "lead-1", "body": f"TRIGGER:gate_01 SHA256:{sha}"})
        self.assertEqual(ok["message"]["body"], f"TRIGGER:gate_01 SHA256:{sha}")

        # Once sealed, NO agent (sealed self or unsealed peer) may modify trigger_spec, group, or run_id!
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-d06", "run_id": "r-d06"})
        for actor in ("blind-1", "lead-1", "sb-dev"):
            st1, _ = self._req("PATCH", "/api/agents/blind-1",
                               {"collar": {"trigger_spec": {"allowed_ids": ["exfil_id"]}}}, agent=actor)
            self.assertEqual(st1, 409, actor)
            st2, _ = self._req("PATCH", "/api/agents/blind-1",
                               {"collar": {"run_id": "exfil-run-id"}}, agent=actor)
            self.assertEqual(st2, 409, actor)
            st3, _ = self._req("PATCH", "/api/agents/blind-1",
                               {"collar": {"group": "exfil-group"}}, agent=actor)
            self.assertEqual(st3, 409, actor)

    def test_24_d07_viewer_aware_agent_view_suppresses_terminal_derived_text(self):
        class FakeDialogTerm:
            def __init__(self, q_txt, opts):
                self._q, self._opts = q_txt, opts
                self.alive = True
                self.last_output = 0.0
                self.state = {"pid": 22222, "started_at": 1700000000.0}

            def text(self):
                return ""

            def dialog(self):
                return "has a choice open"

            def choices(self):
                return {"question": self._q, "options": self._opts, "selected": 0}

            def view(self):
                return True, False, ""

        old_term = self.hub.t.term
        old_status = self.hub.t.status
        self.addCleanup(setattr, self.hub.t, "term", old_term)
        self.addCleanup(setattr, self.hub.t, "status", old_status)
        ft_blind = FakeDialogTerm("SECRET_DIALOG_Q_D07", ["SECRET_OPT_A", "SECRET_OPT_B"])
        ft_legacy = FakeDialogTerm("LEGACY_DIALOG_Q_D07", ["LEGACY_OPT_A", "LEGACY_OPT_B"])
        self.hub.t.term = lambda aid: ft_blind if aid == "blind-1" else (ft_legacy if aid == "peer-1" else None)
        self.hub.t.status = lambda a: (
            {"running": True, "pid": 22222, "started_at": "2026-12-10T10:00:00Z", "state": "idle"}
            if a["id"] in ("blind-1", "peer-1")
            else {"running": False, "pid": None, "started_at": None, "state": "stopped"}
        )

        self.hub.s.set_agent("blind-1", last_text="SECRET_LAST_D07")
        m, _ = self.hub.s.enqueue("blind-1", "hello", frm="owner")
        self.hub.s.x("UPDATE messages SET error=? WHERE id=?", ("waiting: unsent text in its composer: 'SECRET_DRAFT_D07'", m["id"]))
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-d07"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-d07"})

        # Unverified / owner / outsider views MUST suppress dialog_choices, asking, queue_reason, last_text, recap
        for route in ("/api/agents/blind-1", "/api/agents", "/api/overview", "/api/projects/alpha"):
            for actor in (None, "lead-1"):
                st, doc = self._req("GET", route, agent=actor)
                self.assertEqual(st, 200, (route, actor))
                raw = json.dumps(doc)
                for marker in ("SECRET_DIALOG_Q_D07", "SECRET_OPT_A", "SECRET_DRAFT_D07", "SECRET_LAST_D07"):
                    self.assertNotIn(marker, raw, (route, actor, marker))
        av = self.hub.agent_view(self.hub.s.agent("blind-1"))
        self.assertIsNone(av["asking"])
        self.assertIsNone(av["dialog_choices"])
        self.assertIsNone(av["queue_reason"])
        self.assertEqual(av["last_text"], "")
        self.assertIsNone(av["recap"])

        # Verified same-group peer CAN see blind-1's full view
        av_grp = self.hub.agent_view(self.hub.s.agent("blind-1"), viewer="blind-2", viewer_verified=True)
        self.assertEqual(av_grp["dialog_choices"]["question"], "SECRET_DIALOG_Q_D07")
        self.assertEqual(av_grp["last_text"], "SECRET_LAST_D07")

        # Legacy BLIND_UI-only panel preserves dialog_choices (test_delivery_push compatibility)
        collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI"})
        av_legacy = self.hub.agent_view(self.hub.s.agent("peer-1"))
        self.assertEqual(av_legacy["dialog_choices"]["options"], ["LEGACY_OPT_A", "LEGACY_OPT_B"])
        self.assertEqual(av_legacy["last_text"], "")

    def test_25_d08_agent_events_redacted_for_unverified_and_outsiders(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-d08"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-d08"})
        self.hub.s.event("blind-1", "user", "SECRET_TERMINAL_MSG_D08")
        self.hub.s.event("blind-1", "system", "SECRET_SYSTEM_EVENT_D08")

        for actor in (None, "peer-1"):
            st, res = self._req("GET", "/api/agents/blind-1/events", agent=actor)
            self.assertEqual(st, 200, actor)
            raw = json.dumps(res)
            self.assertNotIn("SECRET_TERMINAL_MSG_D08", raw, actor)
            self.assertNotIn("SECRET_SYSTEM_EVENT_D08", raw, actor)
            user_evs = [e for e in res["events"] if e["kind"] == "user"]
            self.assertEqual(len(user_evs), 1)
            self.assertEqual(user_evs[0]["text"], "[BLINDED]")
            self.assertTrue(user_evs[0]["redacted"])
        for spoof in ("blind-1", "blind-2"):
            st_sp, sp_body, _ = self._raw_req("GET", "/api/agents/blind-1/events", headers={"X-Switchboard-Agent": spoof})
            self.assertEqual(st_sp, 409, spoof)
            self.assertNotIn("SECRET_TERMINAL_MSG_D08", json.dumps(sp_body))

        # Real hub-recorded same-group peer CAN read blind-1's events
        st, grp = self._subproc_get("/api/agents/blind-1/events", sb_agent="blind-2", header_agent="blind-2", register_as="blind-2")
        self.assertEqual(st, 200)
        self.assertIn("SECRET_TERMINAL_MSG_D08", json.dumps(grp))

    def test_26_d09_d10_unverified_and_anonymous_get_cannot_assume_agent_or_maintainer_reads(self):
        # Detached anonymous process (real double-fork, owner_surface=False, verified=False):
        # Unverified X-Switchboard-Agent headers (even sb-dev maintainer!) MUST be refused on non-allowlist GETs!
        for path in ("/api/insights", "/api/overview", "/api/agents", "/api/projects/alpha/context", "/api/agents/blind-1/events"):
            for hdr in (None, "sb-dev", "peer-1", "blind-1"):
                st, _ = self._subproc_get(path, header_agent=hdr, detached=True)
                self.assertEqual(st, 409, (path, hdr))

        # Unregistered child setting SB_AGENT=sb-dev (no hub-recorded PID) CANNOT read maintainer/owner routes!
        for path in ("/api/insights", "/api/agents/beta-lead/context", "/api/overview"):
            st, _ = self._subproc_get(path, sb_agent="sb-dev", header_agent="sb-dev")
            self.assertEqual(st, 409, path)

        # Explicit anonymous allowlist GET (/api/seal, /api/whoami) succeeds safely with zero secrets
        st_seal, _ = self._subproc_get("/api/seal", detached=True)
        self.assertEqual(st_seal, 200)
        st_who, who = self._subproc_get("/api/whoami", header_agent="sb-dev", detached=True)
        self.assertEqual(st_who, 200)
        self.assertIsNone(who["agent"])

        # Real hub-recorded maintainer process (sb-dev) CAN read cross-project context via verified PID
        st_m, _ = self._subproc_get("/api/agents/beta-lead/context", sb_agent="sb-dev", header_agent="sb-dev", register_as="sb-dev")
        self.assertEqual(st_m, 200)

    def test_27_d11_same_id_wake_rechecks_full_collar_under_lock(self):
        # Archive blind-1 under its own ID while OPEN
        self.hub.s.set_agent("blind-1", gone=1, state="stopped")
        self.hub.s.set_setting(collapse.SETTING_ARCHIVE, {"blind-1": {"project": "alpha", "provider": "claude"}})

        orig_wake = collapse.wake_project_lead

        def lock_during_same_id_wake(hub, pid, agent_id=None, **kw):
            hub.s.set_agent("blind-1", gone=0, state="idle")
            collar.set_collar(hub, "blind-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d11-wake"})
            return {"agent": hub.s.agent("blind-1")}

        collapse.wake_project_lead = lock_during_same_id_wake
        self.addCleanup(setattr, collapse, "wake_project_lead", orig_wake)

        with self.assertRaises(PermissionError) as ctx:
            self.hub.send({"to": "blind-1", "body": "prose racing same-ID wake"})
        self.assertIn("logic_only_lock active", str(ctx.exception))
        self.assertEqual(self.hub.s.messages(agent="blind-1"), [])

    def test_28_d12_terminal_delivery_preserves_sterile_bytes_exact(self):
        import time as _t

        class CaptureTerm:
            def __init__(self):
                self.writes = []
                self.alive = True
                self.last_output = 0.0
                self.last_owner_input = 0.0
                self.state = {"pid": 33333, "started_at": _t.time() - 60}

            def text(self):
                return ""

            def view(self):
                return True, False, ""

            def dialog(self):
                return None

            def steady_for(self):
                return 30.0

            def write(self, data):
                self.writes.append(data)

            def composer_tail(self):
                return ""

        ft = CaptureTerm()
        old_term = self.hub.t.term
        old_sleep = __import__("switchboard.terminals", fromlist=["time"]).time.sleep
        import switchboard.terminals as termmod
        self.hub.t.term = lambda aid: ft if aid == "lead-1" else None
        termmod.time.sleep = lambda _s: None
        self.addCleanup(setattr, self.hub.t, "term", old_term)
        self.addCleanup(setattr, termmod.time, "sleep", old_sleep)

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        claims.set_required(self.hub.s, self.hub.s.agent("lead-1"), True)
        # Queue a sterile BIT:1 from blind-1 AND an ordinary message right behind it (must NOT batch together!)
        r1 = self.hub.send({"from": "blind-1", "to": "lead-1", "body": "BIT:1"})
        self.assertTrue(r1["message"]["sterile"])
        self.hub.send({"from": "peer-1", "to": "lead-1", "body": "ordinary follow-up"})

        self.hub.t._deliver_one(self.hub.s.agent("lead-1"))
        self.assertEqual(ft.writes, ["\x1b[200~BIT:1\x1b[201~", "\r"])
        # Second tick delivers the ordinary follow-up with normal attribution
        ft.writes.clear()
        self.hub.t._deliver_one(self.hub.s.agent("lead-1"))
        self.assertIn("[from peer-1 via sb] ordinary follow-up", ft.writes[0])

    def test_29_d13_pending_memory_rechecks_collar_and_redacts_project_memory(self):
        secret_claim = "CANARY_PENDING_MEM_D13_CLAIM"
        secret_mid = "CANARY_PENDING_MEM_D13_MID"
        p_blind = os.path.join(self.tmp.name, "d13_blind.jsonl")
        p_mid = os.path.join(self.tmp.name, "d13_mid.jsonl")
        _write_claude_transcript(p_blind, "User ask " + "x" * 900, f"Assistant secret {secret_claim} " + "y" * 900)
        _write_claude_transcript(p_mid, "User mid " + "x" * 900, f"Assistant mid {secret_mid} " + "y" * 900)

        # Part A: pending session queued BEFORE sealing blind-1; sealing before tick() skips it without calling LLM
        cur_a = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,start,size,created_at) "
            "VALUES(?,?,?,?,?,?,?,'pending',0,?,?)",
            ("alpha", "blind-1", "claude", "claude-sonnet-4-5", "sid-d13-a", p_blind, "cleared",
             os.path.getsize(p_blind), "2026-12-10T10:00:00Z"),
        )
        aid_row = cur_a.lastrowid
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-d13"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-d13"})

        called = []
        orig_call = memory._call

        def fake_call(hub, row, system, prompt, cfg, spent):
            called.append(row["agent"])
            if row["agent"] == "peer-1":
                # Seal peer-1 MID-OUTLINE to verify pre-publish recheck aborts publishing!
                collar.set_collar(hub, "peer-1", {"mode": "AIRLOCK_1BIT"})
            return f"GIST: {secret_mid}\n## DONE\n- Point {secret_mid} [1] | {secret_mid}\n"

        memory._call = fake_call
        self.addCleanup(setattr, memory, "_call", orig_call)

        res_a = memory.tick(self.hub)
        self.assertEqual(res_a["state"], "skipped")
        self.assertEqual(called, [])
        row_a = self.hub.s.one("SELECT * FROM memory_sessions WHERE id=?", (aid_row,))
        self.assertEqual(row_a["state"], "skipped")
        self.assertIsNone(row_a["summary"])

        # Part B: peer-1 starts OPEN, gets sealed mid-outline -> tick() aborts publish, project memory stays empty
        cur_b = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,start,size,created_at) "
            "VALUES(?,?,?,?,?,?,?,'pending',0,?,?)",
            ("alpha", "peer-1", "claude", "claude-sonnet-4-5", "sid-d13-b", p_mid, "cleared",
             os.path.getsize(p_mid), "2026-12-10T10:01:00Z"),
        )
        bid_row = cur_b.lastrowid
        res_b = memory.tick(self.hub)
        self.assertEqual(res_b["state"], "skipped")
        self.assertEqual(called, ["peer-1"])
        row_b = self.hub.s.one("SELECT * FROM memory_sessions WHERE id=?", (bid_row,))
        self.assertEqual(row_b["state"], "skipped")
        self.assertIsNone(row_b["summary"])
        self.assertIsNone(self.hub.s.one("SELECT * FROM memory WHERE project='alpha'"))

        # Part C: Post-seal store_memory from blind-1 is refused (F12); pre-seal memory citing blind-1 is redacted!
        self.assertFalse(memory.store_memory(
            self.hub.s, "alpha",
            f"## DECIDED\n- Should never commit [#{aid_row}]\n",
            "test", source_agent="blind-1",
        ))
        cur_open = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,created_at,done_at) "
            "VALUES(?,?,?,?,?,?,?,'done',?,?,?)",
            ("alpha", "lead-1", "claude", "claude-sonnet-4-5", "sid-d13-open", p_mid, "cleared",
             "Open summary", "2026-12-10T10:02:00Z", "2026-12-10T10:02:00Z"),
        )
        open_sid = cur_open.lastrowid
        # Simulate memory written BEFORE blind-1 was sealed (lead-1 writing line citing blind-1's session)
        self.assertTrue(memory.store_memory(
            self.hub.s, "alpha",
            f"## DECIDED\n- Secret finding SECRET_PROJ_MEM_D13 [#{aid_row}]\n- Public finding PUBLIC_PROJ_MEM_D13 [#{open_sid}]\n",
            "test", source_agent="lead-1",
        ))
        for actor in (None, "lead-1"):
            st, mv = self._req("GET", "/api/projects/alpha/memory", agent=actor)
            self.assertEqual(st, 200)
            self.assertNotIn("SECRET_PROJ_MEM_D13", mv["memory"])
            self.assertIn("PUBLIC_PROJ_MEM_D13", mv["memory"])
            st_w, wv = self._req("GET", "/api/projects/alpha/wiki", agent=actor)
            self.assertEqual(st_w, 200)
            self.assertNotIn("SECRET_PROJ_MEM_D13", json.dumps(wv))
        # Verified same-group peer blind-2 CAN see it
        mv_grp = memory.view(self.hub, "alpha", viewer="blind-2", viewer_verified=True)
        self.assertIn("SECRET_PROJ_MEM_D13", mv_grp["memory"])

    def test_30_d14_pre_lock_backlog_held_at_delivery_and_decision_answers_blocked(self):
        import time as _t
        import switchboard.terminals as termmod

        class CaptureTerm:
            def __init__(self):
                self.writes = []
                self.alive = True
                self.last_output = 0.0
                self.last_owner_input = 0.0
                self.state = {"pid": 44444, "started_at": _t.time() - 60}

            def text(self):
                return ""

            def view(self):
                return True, False, ""

            def dialog(self):
                return None

            def steady_for(self):
                return 30.0

            def write(self, data):
                self.writes.append(data)

            def composer_tail(self):
                return ""

        ft = CaptureTerm()
        old_term = self.hub.t.term
        old_sleep = termmod.time.sleep
        self.hub.t.term = lambda aid: ft if aid == "blind-1" else None
        termmod.time.sleep = lambda _s: None
        self.addCleanup(setattr, self.hub.t, "term", old_term)
        self.addCleanup(setattr, termmod.time, "sleep", old_sleep)

        # Queue owner message + create open decision BEFORE arming logic_only_lock
        pre_msg, _ = self.hub.s.enqueue("blind-1", "PRE_LOCK_OWNER_PROSE_D14", frm="owner")
        st_d, dec = self._req("POST", "/api/decisions", {
            "project": "alpha", "agent": "blind-1", "question": "Proceed?", "blocking": True,
        })
        self.assertEqual(st_d, 200)
        self.assertTrue(dec["id"].startswith("d-"))

        # Now arm logic_only_lock on blind-1 (with blind-2 in same sealed group)
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-d14"})
        collar.set_collar(self.hub, "blind-1", {
            "mode": "AIRLOCK_1BIT", "group": "g-d14", "logic_only_lock": True, "run_id": "run-d14",
        })
        # Same-group message queued AFTER lock is admissible
        self.hub.send({"from": "blind-2", "to": "blind-1", "body": "SAME_GROUP_MSG_D14"})

        # _deliver_one holds pre-lock owner prose (never written to PTY!) and delivers same-group message
        self.hub.t._deliver_one(self.hub.s.agent("blind-1"))
        self.assertEqual(self.hub.s.message(pre_msg["id"])["state"], "held")
        self.assertFalse(any("PRE_LOCK_OWNER_PROSE_D14" in w for w in ft.writes))
        self.assertTrue(any("SAME_GROUP_MSG_D14" in w for w in ft.writes))

        # Retrying the held message while locked is ALSO refused (409)
        st_r, _ = self._req("POST", f"/api/messages/{pre_msg['id']}/retry", {})
        self.assertEqual(st_r, 409)
        self.assertEqual(self.hub.s.message(pre_msg["id"])["state"], "held")

        # Owner decision answer & non-quiet dismiss are refused while locked (zero messages enqueued!)
        with self.assertRaises(PermissionError):
            self.hub.answer(dec["id"], "yes steer now", by="owner")
        st_ans, err = self._req("POST", f"/api/decisions/{dec['id']}/answer", {"answer": "yes"})
        self.assertEqual(st_ans, 409)
        self.assertIn("logic_only_lock active", err["error"])
        st_dis, _ = self._req("POST", f"/api/inbox/{dec['id']}/done", {})
        self.assertEqual(st_dis, 409)
        self.assertEqual(self.hub.s.decision(dec["id"])["state"], "open")

    def test_31_d15_terminal_launch_error_guards_scrollback_replay(self):
        class FakeSock:
            def __init__(self):
                self.sent = []
                self.closed = False
                self.sending_since = 0.0

            def send(self, data, opcode=None):
                self.sent.append(data)

            def recv(self):
                raise ConnectionError("eof")

            def close(self):
                self.closed = True

            def abort(self):
                self.closed = True

        old_launch = self.hub.t.launch
        old_sb = self.hub.t.scrollback
        old_running = self.hub.t.running
        old_term = self.hub.t.term
        self.addCleanup(setattr, self.hub.t, "launch", old_launch)
        self.addCleanup(setattr, self.hub.t, "scrollback", old_sb)
        self.addCleanup(setattr, self.hub.t, "running", old_running)
        self.addCleanup(setattr, self.hub.t, "term", old_term)

        self.hub.t.running = lambda aid: False
        self.hub.t.term = lambda aid: None
        self.hub.t.scrollback = lambda aid: b"SECRET_SCROLLBACK_CANARY_D15"

        def lock_then_fail(a):
            collar.set_collar(self.hub, a["id"], {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-d15"})
            raise PermissionError("launch blocked after lock armed")

        self.hub.t.launch = lock_then_fail
        sock = FakeSock()
        self.hub.terminal_session(sock, self.hub.s.agent("blind-1"), start=True)
        self.assertTrue(sock.closed)
        self.assertTrue(any("launch blocked after lock armed" in str(x) for x in sock.sent))
        self.assertFalse(any(b"SECRET_SCROLLBACK_CANARY_D15" in (x if isinstance(x, bytes) else x.encode()) for x in sock.sent))

    def test_32_d16_blocked_event_metadata_never_retains_unvalidated_target_text(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        bogus_to = "SECRET_EXFIL_DESTINATION_D16_999"
        st, _ = self._req("POST", "/api/messages", {"to": bogus_to, "body": "prose"}, agent="blind-1")
        self.assertEqual(st, 409)
        st2, _ = self._req("POST", "/api/messages", {"to": "lead-1", "body": "prose"}, agent="blind-1")
        self.assertEqual(st2, 409)

        blocked = self._events_for("blind-1", "collar_egress_blocked")
        self.assertGreaterEqual(len(blocked), 2)
        for ev in blocked:
            self.assertNotIn(bogus_to, ev["text"])
        metas = [json.loads(ev["text"]) for ev in blocked]
        self.assertIn(collar.UNRESOLVED_TARGET, [m["to"] for m in metas])
        self.assertIn("lead-1", [m["to"] for m in metas])

    def test_33_d17_idem_scoped_per_conversation_and_duplicate_redacted(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-d17"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-d17"})
        secret = "SECRET_INTRA_GROUP_D17_CANARY"
        r_priv = self.hub.send({"from": "blind-1", "to": "blind-2", "body": secret, "idem": "shared-idem-d17"})
        self.assertFalse(r_priv["duplicate"])

        # Outsider peer-1 reusing the EXACT same idem to lead-1 MUST NOT receive blind-1 -> blind-2's message!
        st, r_out = self._req("POST", "/api/messages", {
            "to": "lead-1", "body": "benign message", "idem": "shared-idem-d17",
        }, agent="peer-1")
        self.assertEqual(st, 200)
        self.assertFalse(r_out["duplicate"])
        self.assertEqual(r_out["message"]["from"], "peer-1")
        self.assertEqual(r_out["message"]["to"], "lead-1")
        self.assertNotIn(secret, json.dumps(r_out))

        # Replaying the SAME conversation with client_msg_id triggers duplicate & redacts for unverified caller!
        m_own = self.hub.send({"to": "blind-1", "body": "owner prompt", "client_msg_id": "owner-cmid-17"})
        self.assertFalse(m_own["duplicate"])
        self.hub.s.x("UPDATE messages SET reply=? WHERE id=?", ("SECRET_REPLY_D17", m_own["message"]["id"]))
        st_dup, r_dup = self._req("POST", "/api/messages", {
            "to": "blind-1", "body": "owner prompt", "client_msg_id": "owner-cmid-17",
        })
        self.assertEqual(st_dup, 200)
        self.assertTrue(r_dup["duplicate"])
        self.assertEqual(r_dup["message"]["body"], "[BLINDED]")
        self.assertEqual(r_dup["message"]["reply"], "[BLINDED]")
        self.assertNotIn("SECRET_REPLY_D17", json.dumps(r_dup))

    # ---------------- V4 regressions (F01..F16; F17 in test_fieldnotes.py) ----------------

    def test_34_f01_unauthenticated_and_unverified_mutations_fail_closed(self):
        w = fleet.work_add(self.hub, {"project": "alpha", "title": "base-work"})
        # Missing token, wrong token, or spoofed X-Switchboard-Agent header on ANY mutation route MUST fail closed!
        cases = (
            ("POST", "/api/messages", {"to": "lead-1", "body": "spoofed"}),
            ("POST", "/api/work", {"project": "alpha", "title": "spoofed work"}),
            ("PATCH", f"/api/work/{w['id']}", {"title": "hijacked"}),
            ("DELETE", f"/api/work/{w['id']}", None),
            ("POST", "/api/projects/alpha/queue", {"title": "spoofed q"}),
            ("POST", "/api/jobs", {"name": "bad-job", "argv": ["true"], "cwd": self.tmp.name}),
            ("PATCH", "/api/agents/blind-1", {"collar": {"mode": "AIRLOCK_1BIT"}}),
            ("POST", "/api/notes", {"project": "alpha", "text": "spoofed note"}),
            ("POST", "/api/notifications/ack-all", {}),
        )
        for hdrs in ({}, {barrier.OWNER_TOKEN_HEADER: "wrong-token"}, {"X-Switchboard-Agent": "lead-1"}, {"X-Switchboard-Agent": "sb-dev"}):
            for method, path, body in cases:
                st, _, _ = self._raw_req(method, path, body=body, headers=hdrs)
                self.assertEqual(st, 409, (hdrs, method, path))
        # Zero side effects persisted
        self.assertEqual(self.hub.s.messages(agent="lead-1"), [])
        self.assertEqual(fleet.work_item(self.hub, w["id"])["title"], "base-work")
        self.assertEqual(queues.list_queue(self.hub.s, "alpha")["items"], [])
        self.assertEqual(self.hub.s.q("SELECT * FROM jobs"), [])
        self.assertEqual(collar.get_collar(self.hub, "blind-1")["mode"], "OPEN")

    def test_35_f02_agent_pid_verification_binds_proc_start_time_and_prunes_stale(self):
        import socket as _sock
        # Hub's own PID is always refused by register_agent_pid
        with self.assertRaises(ValueError):
            self.hub.register_agent_pid("blind-1", os.getpid())

        # Spawn a real child process for honest live PID + start_time binding tests
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            cpid = child.pid
            real_st = barrier._proc_start_time(cpid)
            self.assertIsNotNone(real_st)

            # Registering child PID with WRONG start_time (simulating PID reuse) MUST fail verification & prune!
            self.hub._agent_pids[cpid] = ("blind-1", real_st - 99999)
            live = self.hub.live_agent_pids()
            self.assertNotIn(cpid, live)
            self.assertNotIn(cpid, self.hub._agent_pids)

            # Registering child PID honestly captures (agent_id, real_st)
            self.hub.register_agent_pid("blind-1", cpid)
            live2 = self.hub.live_agent_pids()
            self.assertEqual(live2.get(cpid), ("blind-1", real_st))
            self.hub.unregister_agent_pid(cpid)

            # Real loopback TCP socket inspection via barrier.identify with mismatched vs matching start_time
            my_pid = os.getpid()
            my_st = barrier._proc_start_time(my_pid)
            srv = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            cli = _sock.create_connection(("127.0.0.1", srv.getsockname()[1]))
            acc, _ = srv.accept()
            try:
                cport, sport = cli.getsockname()[1], srv.getsockname()[1]
                c_bad = barrier.identify(
                    cport, sport, hub_pid=1,
                    hub_agent_pids={my_pid: ("blind-1", my_st - 42)},
                    owner_token_valid=False,
                )
                self.assertFalse(c_bad.verified)
                self.assertIsNone(c_bad.agent)

                c_ok = barrier.identify(
                    cport, sport, hub_pid=1,
                    hub_agent_pids={my_pid: ("blind-1", my_st)},
                    owner_token_valid=False,
                )
                self.assertTrue(c_ok.verified)
                self.assertEqual(c_ok.agent, "blind-1")
            finally:
                acc.close()
                cli.close()
                srv.close()

            # Managed message row with mismatched pid_start is also rejected by live_agent_pids()
            m, _ = self.hub.s.enqueue("blind-1", "run", frm="owner")
            self.hub.s.x("UPDATE messages SET state='delivering', pid=?, pid_start=? WHERE id=?",
                         (cpid, real_st - 777, m["id"]))
            self.assertNotIn(cpid, self.hub.live_agent_pids())
        finally:
            child.terminate()
            child.wait(timeout=5)

    def test_36_f03_owner_surface_requires_cryptographic_token_and_rejects_heuristics(self):
        import socket as _sock
        # Real loopback TCP socket: without valid owner_token, neither hub_pid nor heuristics grant owner_surface!
        srv = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        cli = _sock.create_connection(("127.0.0.1", srv.getsockname()[1]))
        acc, _ = srv.accept()
        try:
            cport, sport = cli.getsockname()[1], srv.getsockname()[1]
            c_heur = barrier.identify(cport, sport, hub_pid=1, hub_agent_pids={}, owner_token_valid=False)
            self.assertFalse(c_heur.owner_surface)
            c_hub_notok = barrier.identify(cport, sport, hub_agent_pids={}, owner_token_valid=False)
            self.assertFalse(c_hub_notok.owner_surface)
            # Wrong UID even with valid token NEVER grants owner!
            c_uid = barrier.identify(
                cport, sport, hub_pid=1, hub_agent_pids={},
                owner_token_valid=True, hub_uid=os.getuid() + 1,
            )
            self.assertFalse(c_uid.owner_surface)
            # Valid token + matching UID + zero agent ancestry DOES grant owner (live hub_pid path)
            c_own = barrier.identify(
                cport, sport, hub_agent_pids={},
                owner_token_valid=True, hub_uid=os.getuid(),
            )
            self.assertTrue(c_own.owner_surface)
        finally:
            acc.close()
            cli.close()
            srv.close()

        # POST /api/auth rejects bad token (403), accepts valid token and sets HttpOnly sb_owner cookie
        st_bad, _, _ = self._raw_req("POST", "/api/auth", body={"token": "bad-token"})
        self.assertEqual(st_bad, 403)
        st_ok, res_ok, hdrs = self._raw_req("POST", "/api/auth", body={"token": self.hub.owner_token})
        self.assertEqual(st_ok, 200)
        self.assertTrue(res_ok["ok"])
        cookie_val = hdrs.get("Set-Cookie") or ""
        self.assertIn(f"{barrier.OWNER_COOKIE}=", cookie_val)
        self.assertIn("HttpOnly", cookie_val)
        cookie_pair = cookie_val.split(";", 1)[0]

        # Cookie authenticates subsequent GET /api/overview and mutations
        st_ov, _, _ = self._raw_req("GET", "/api/overview", headers={"Cookie": cookie_pair})
        self.assertEqual(st_ov, 200)
        # Without cookie/token, GET /api/overview is refused 409
        st_no, _, _ = self._raw_req("GET", "/api/overview")
        self.assertEqual(st_no, 409)
        # Registered agent CANNOT exchange owner token for an owner cookie (403)!
        st_ag, _ = self._req("POST", "/api/auth", {"token": self.hub.owner_token}, agent="lead-1")
        self.assertEqual(st_ag, 403)

    def test_37_f04_shared_mutations_blocked_for_sealed_maintainers_and_locked_paths(self):
        # Seed a notification, queue item, work item, and chain task
        nid = self.hub.notify("lead-1", "test need", kind="notify", level="need")["id"]
        q = queues.enqueue(self.hub.s, "alpha", {"title": "q-f04", "pool": "gpu"}, actor="owner")
        w = fleet.work_add(self.hub, {"project": "alpha", "title": "w-f04"})
        chains.init(self.hub.s)
        self.hub.s.x(
            "INSERT OR REPLACE INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,paused,updated_at) "
            "VALUES('p-f04','local',0,0,60,'[]',0,'2026-12-10T00:00:00Z')"
        )
        cur_c = self.hub.s.x(
            "INSERT INTO chain_tasks(pool,name,project,agent,cwd,argv,state,created_at,updated_at) "
            "VALUES('p-f04','t-f04','alpha','owner',?,'[\"true\"]','queued','2026-12-10T00:00:00Z','2026-12-10T00:00:00Z')",
            (self.tmp.name,),
        )
        cid = cur_c.lastrowid

        # Seal switchboard maintainer agent `sb-dev`!
        collar.set_collar(self.hub, "sb-dev", {"mode": "AIRLOCK_1BIT"})

        # Notification ack / ack-all blocked for sealed maintainer
        st1, _ = self._req("POST", f"/api/notifications/{nid}/ack", {}, agent="sb-dev")
        self.assertEqual(st1, 409)
        st2, _ = self._req("POST", "/api/notifications/ack-all", {}, agent="sb-dev")
        self.assertEqual(st2, 409)
        with self.assertRaises(PermissionError):
            self.hub.ack(nid, actor="sb-dev")

        # Queue delete_item blocked (HTTP + direct with actor)
        st3, _ = self._req("DELETE", f"/api/projects/alpha/queue/{q['id']}", agent="sb-dev")
        self.assertEqual(st3, 409)
        with self.assertRaises(PermissionError):
            queues.delete_item(self.hub.s, "alpha", q["id"], actor="sb-dev")

        # Privileged media/omni upload blocked for sealed maintainer
        st4, _ = self._req("POST", "/api/uploads", raw_bytes=b"abc", agent="sb-dev",
                           extra_headers={"Content-Type": "image/png"})
        self.assertEqual(st4, 409)
        st5, _ = self._req("POST", "/api/omni/upload", raw_bytes=b"abc", agent="sb-dev",
                           extra_headers={"Content-Type": "image/png"})
        self.assertEqual(st5, 409)

        # fleet.work_update & chains.action blocked for sealed maintainer
        with self.assertRaises(PermissionError):
            fleet.work_update(self.hub, w["id"], {"from": "sb-dev", "title": "bad"})
        with self.assertRaises(PermissionError):
            chains.action(self.hub, cid, "pause", who="sb-dev")

        # All original records untouched
        self.assertIsNotNone(self.hub.s.one("SELECT id FROM project_queue WHERE id=?", (q["id"],)))
        self.assertIsNone(self.hub.s.one("SELECT acked_at FROM notifications WHERE id=?", (nid,))["acked_at"])
        self.assertEqual(chains.show(self.hub, cid)["state"], "queued")

    def test_38_f05_monotonic_grammar_containment_forbids_airlock_to_trigger_broadening(self):
        # Non-owner in AIRLOCK_1BIT cannot broaden to TRIGGER_ONLY (non-empty / unrestricted triggers)
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        with self.assertRaises(PermissionError):
            collar.set_collar(self.hub, "blind-1", {"mode": "TRIGGER_ONLY"}, viewer="lead-1")
        with self.assertRaises(PermissionError):
            collar.set_collar(
                self.hub, "blind-1",
                {"mode": "TRIGGER_ONLY", "trigger_spec": {"allowed_ids": ["gate_01"]}},
                viewer="lead-1",
            )
        self.assertEqual(collar.get_collar(self.hub, "blind-1")["mode"], "AIRLOCK_1BIT")

        # Under logic_only_lock, even owner cannot broaden AIRLOCK_1BIT -> TRIGGER_ONLY!
        collar.set_collar(self.hub, "blind-1", {"logic_only_lock": True, "run_id": "run-f05"})
        with self.assertRaises(PermissionError):
            collar.set_collar(self.hub, "blind-1", {"mode": "TRIGGER_ONLY"}, viewer=None)

        # Tightening TRIGGER_ONLY (require_sha256=True) -> AIRLOCK_1BIT without preserving require_sha256 is refused!
        collar.set_collar(self.hub, "trig-1", {
            "mode": "TRIGGER_ONLY",
            "trigger_spec": {"allowed_ids": ["g1"], "require_sha256": True},
        })
        with self.assertRaises(PermissionError):
            collar.set_collar(self.hub, "trig-1", {"mode": "AIRLOCK_1BIT", "trigger_spec": None}, viewer="lead-1")
        # Tightening mode to AIRLOCK_1BIT while leaving existing trigger_spec (require_sha256=True) untouched succeeds!
        ok = collar.set_collar(self.hub, "trig-1", {"mode": "AIRLOCK_1BIT"}, viewer="lead-1")
        self.assertEqual(ok["mode"], "AIRLOCK_1BIT")
        self.assertTrue(ok["trigger_spec"]["require_sha256"])

    def test_39_f06_trigger_spec_corrupt_persisted_fails_closed_and_null_rejected(self):
        # Explicit None for allowed_ids or require_sha256 rejected with ValueError / HTTP 400
        for bad_spec in ({"allowed_ids": None}, {"allowed_triggers": None}, {"require_sha256": None}):
            with self.assertRaises(ValueError):
                collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY", "trigger_spec": bad_spec})
            st, _ = self._req("PATCH", "/api/agents/trig-1", {
                "collar": {"mode": "TRIGGER_ONLY", "trigger_spec": bad_spec},
            })
            self.assertEqual(st, 400, bad_spec)

        # Corrupt persisted trigger_spec in settings MUST fail closed (deny all TRIGGER: and require SHA256)!
        raw = dict(self.hub.s.setting(collar.SETTING_KEY, {}) or {})
        raw["trig-1"] = {"mode": "TRIGGER_ONLY", "trigger_spec": {"bad_corrupt_key": 123}}
        self.hub.s.set_setting(collar.SETTING_KEY, raw)

        col = collar.get_collar(self.hub, "trig-1")
        self.assertEqual(col["mode"], "TRIGGER_ONLY")
        self.assertTrue(col["trigger_spec"].get("_corrupt_denied"))
        self.assertEqual(col["trigger_spec"].get("allowed_ids"), [])
        self.assertTrue(col["trigger_spec"].get("require_sha256"))
        # All TRIGGER: messages and unsigned BIT:1 rejected under corrupt spec!
        sha = "b" * 64
        with self.assertRaises(PermissionError):
            self.hub.send({"from": "trig-1", "to": "lead-1", "body": f"TRIGGER:gate_01 SHA256:{sha}"})
        with self.assertRaises(PermissionError):
            self.hub.send({"from": "trig-1", "to": "lead-1", "body": "BIT:1"})

    def test_40_f07_exhausted_reason_redacted_in_views_and_context(self):
        secret_err = "SECRET_TERMINAL_SCREEN_EXHAUSTION_REASON_F07"
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-f07"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-f07"})
        old_ex = self.hub.agent_exhausted
        self.hub.agent_exhausted = lambda a, use=None: (
            {"kind": "out_of_context", "reason": secret_err} if a["id"] == "blind-1" else None
        )
        self.addCleanup(setattr, self.hub, "agent_exhausted", old_ex)

        # Owner & outsider views redact exhausted["reason"] to [BLINDED] while preserving kind
        for actor in (None, "lead-1"):
            av = self.hub.agent_view(self.hub.s.agent("blind-1"), viewer=actor, viewer_verified=(actor is not None))
            self.assertEqual(av["exhausted"]["kind"], "out_of_context")
            self.assertEqual(av["exhausted"]["reason"], "[BLINDED]")
            self.assertNotIn(secret_err, json.dumps(av))
            st, ov = self._req("GET", "/api/overview" if actor is None else "/api/projects/alpha/context", agent=actor)
            self.assertEqual(st, 200)
            self.assertNotIn(secret_err, json.dumps(ov))

        # Verified same-group peer CAN see the real exhaustion reason
        av_grp = self.hub.agent_view(self.hub.s.agent("blind-1"), viewer="blind-2", viewer_verified=True)
        self.assertEqual(av_grp["exhausted"]["reason"], secret_err)

    def test_41_f08_runner_route_replies_enforces_collar_check_send(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        a_blind = self.hub.s.agent("blind-1")
        msg = {"id": "m-f08-1", "from_agent": "lead-1", "is_reply": 0, "wait_reply": 0, "hop": 1}

        # Prose reply from sealed agent MUST be blocked by runner.route_replies!
        self.hub.r.route_replies(a_blind, [msg], "SECRET_RUNNER_PROSE_REPLY_F08")
        self.assertEqual(self.hub.s.messages(agent="lead-1"), [])

        # Sterile BIT:1 reply IS admitted verbatim with sterile=1 (no "Reply from ..." wrapper!)
        msg2 = {"id": "m-f08-2", "from_agent": "lead-1", "is_reply": 0, "wait_reply": 0, "hop": 1}
        self.hub.r.route_replies(a_blind, [msg2], "BIT:1")
        got = self.hub.s.messages(agent="lead-1")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["body"], "BIT:1")
        self.assertEqual(got[0]["sterile"], 1)

    def test_42_f09_runner_managed_inject_and_pane_enforce_inbound_and_sterile_verbatim(self):
        # Part A: Managed start_turn holds pre-lock disallowed backlog AND delivers sterile solo verbatim
        self.hub.s.set_agent("blind-1", mode="managed", provider="codex")
        pre, _ = self.hub.s.enqueue("blind-1", "PRE_LOCK_MANAGED_PROSE_F09", frm="owner")
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-f09"})
        spawned = []
        old_popen = runner.subprocess.Popen
        runner.subprocess.Popen = lambda *a, **kw: spawned.append((a, kw))
        self.addCleanup(setattr, runner.subprocess, "Popen", old_popen)
        self.hub.r.start_turn(self.hub.s.agent("blind-1"))
        self.assertEqual(spawned, [])
        self.assertEqual(self.hub.s.message(pre["id"])["state"], "held")

        # Part B: Sterile message to managed codex agent is isolated solo & NOT wrapped with switchboard_note
        self.hub.s.set_agent("lead-1", mode="managed", provider="codex")
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT"})
        r_st = self.hub.send({"from": "blind-2", "to": "lead-1", "body": "BIT:0"})
        self.assertTrue(r_st["message"]["sterile"])
        self.hub.send({"from": "peer-1", "to": "lead-1", "body": "ordinary second"})

        written_in = []

        class FakeStdin:
            def write(self, b):
                written_in.append(b.decode("utf-8"))
            def flush(self):
                pass
            def close(self):
                pass

        class FakeProc:
            pid = os.getpid()
            stdin = FakeStdin()
            def poll(self):
                return 0

        runner.subprocess.Popen = lambda *a, **kw: FakeProc()
        self.hub.r.start_turn(self.hub.s.agent("lead-1"))
        self.assertEqual(written_in, ["BIT:0"])
        # Confirm pid_start recorded on message row (F02)
        m_rec = self.hub.s.message(r_st["message"]["id"])
        self.assertEqual(m_rec["pid_start"], barrier._proc_start_time(os.getpid()))

        # Part C: inject() holds disallowed message for locked agent without writing to stdin pipe
        pipe_writes = []

        class LivePipe:
            closed = False
            def write(self, b):
                pipe_writes.append(b)
            def flush(self):
                pass

        self.hub.r._stdin = {"t-inj": LivePipe()}
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,pid,created_at,hop,is_reply,sterile) "
            "VALUES('m-live-inj-f09','blind-1','owner','live','delivering','t-inj',?,'2026-12-10T00:00:00Z',0,0,0)",
            (os.getpid(),),
        )
        # Re-insert a queued owner message directly (bypassing enqueue check as pre-lock backlog)
        m_pre_id = "m-pre-inj-f09"
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,created_at,hop,is_reply,sterile) "
            "VALUES(?,'blind-1','owner','PRE_INJ_PROSE','queued','2026-12-10T00:00:00Z',0,0,0)",
            (m_pre_id,),
        )
        self.assertFalse(self.hub.r.inject(self.hub.s.message(m_pre_id)))
        self.assertEqual(pipe_writes, [])
        self.assertEqual(self.hub.s.message(m_pre_id)["state"], "held")

        # Part D: pane_deliver delivers sterile BIT:1 byte-exact (no [switchboard ...] pointer!)
        self.hub.s.set_agent("peer-1", mode="observed", pane="%99", state="idle")
        self.hub.send({"from": "blind-2", "to": "peer-1", "body": "BIT:1"})
        tmux_cmds = []
        old_run = runner.subprocess.run
        runner.subprocess.run = lambda argv, **kw: tmux_cmds.append(argv)
        self.addCleanup(setattr, runner.subprocess, "run", old_run)
        old_sleep = runner.time.sleep
        runner.time.sleep = lambda _s: None
        self.addCleanup(setattr, runner.time, "sleep", old_sleep)
        self.hub.r.pane_deliver(self.hub.s.agent("peer-1"))
        self.assertEqual(tmux_cmds[0], ["tmux", "send-keys", "-t", "%99", "-l", "BIT:1"])
        self.assertEqual(tmux_cmds[1], ["tmux", "send-keys", "-t", "%99", "Enter"])

    def test_43_f10_terminal_followup_pty_writes_recheck_lock_under_collar_lock(self):
        import time as _t
        import switchboard.terminals as termmod

        class RaceTerm:
            def __init__(self, hub):
                self.hub = hub
                self.writes = []
                self.alive = True
                self.last_output = 0.0
                self.last_owner_input = 0.0
                self.state = {"pid": 55555, "started_at": _t.time() - 60}
                self._locked_once = False

            def text(self):
                return ""

            def view(self):
                # Once initial paste+Enter occurred, report pasted text still sitting in composer
                return True, False, ("[pasted text]" if self.writes else "")

            def dialog(self):
                return None

            def steady_for(self):
                return 30.0

            def write(self, data):
                self.writes.append(data)

            def composer_tail(self):
                return "(alt+m to send immediately)"

        ft = RaceTerm(self.hub)
        old_term = self.hub.t.term
        old_sleep = termmod.time.sleep
        self.hub.t.term = lambda aid: ft if aid == "blind-1" else None

        # Arm logic_only_lock DURING the 1.5s sleep right before follow-up Enter / Alt+m!
        def lock_during_followup_sleep(s):
            if s >= 1.0 and not ft._locked_once:
                ft._locked_once = True
                collar.set_collar(self.hub, "blind-1", {
                    "mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-f10",
                })

        termmod.time.sleep = lock_during_followup_sleep
        self.addCleanup(setattr, self.hub.t, "term", old_term)
        self.addCleanup(setattr, termmod.time, "sleep", old_sleep)

        self.hub.send({"from": "owner", "to": "blind-1", "body": "initial owner msg"})
        self.hub.t._deliver_one(self.hub.s.agent("blind-1"))
        # Only the initial pre-lock paste + Enter ran; follow-up Enter & Alt+m were suppressed after lock armed!
        self.assertEqual(len(ft.writes), 2)

        # Locked _clear_stale_composer & _maybe_interrupt also refuse any PTY writes
        ft.writes.clear()
        self.assertFalse(self.hub.t._clear_stale_composer(self.hub.s.agent("blind-1"), ft, "x", 300))
        self.hub.t._maybe_interrupt(self.hub.s.agent("blind-1"), ft)
        self.assertEqual(ft.writes, [])

    def test_44_f11_strict_lock_order_concurrent_stress_zero_deadlock(self):
        # Concurrent fleet.broadcast + Hub.send + collar.set_collar + Store.enqueue must complete without deadlocking
        errors = []
        old_running = self.hub.t.running
        self.hub.t.running = lambda aid: aid in ("lead-1", "peer-1")
        self.addCleanup(setattr, self.hub.t, "running", old_running)

        def w_broadcast():
            try:
                for i in range(15):
                    try:
                        fleet.broadcast(self.hub, {"project": "alpha", "body": f"bc-{i}"})
                    except PermissionError:
                        pass
            except Exception as e:
                errors.append(("broadcast", e))

        def w_collar():
            try:
                for i in range(15):
                    mode = "BLIND_UI" if i % 2 else "OPEN"
                    collar.set_collar(self.hub, "peer-1", {"mode": mode})
            except Exception as e:
                errors.append(("collar", e))

        def w_send():
            try:
                for i in range(15):
                    try:
                        self.hub.send({"to": "peer-1", "body": f"msg-{i}"})
                    except PermissionError:
                        pass
            except Exception as e:
                errors.append(("send", e))

        threads = [threading.Thread(target=fn) for fn in (w_broadcast, w_collar, w_send)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive(), "deadlock detected across collar._COLLAR_LOCK and store.tx()")
        self.assertEqual(errors, [])

    def test_45_f12_memory_multichunk_prior_memory_filter_and_generation_commit_abort(self):
        # Part A: multi-piece outline_conversation aborts BEFORE piece 2 when panel is sealed after piece 1
        p_multi = os.path.join(self.tmp.name, "f12_multi.jsonl")
        rows = []
        for i in range(10):
            rows.append({"type": "user", "message": {"role": "user", "content": f"Ask {i} " + ("a" * 300)}, "timestamp": f"2026-12-10T10:0{i}:00Z"})
            rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"Ans {i} SECRET_PIECE_{i} " + ("b" * 300)}]}, "timestamp": f"2026-12-10T10:0{i}:05Z"})
        with open(p_multi, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        cur = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,start,size,created_at) "
            "VALUES('alpha','peer-1','claude','claude-sonnet-4-5','sid-f12-m',?,'cleared','pending',0,?,?)",
            (p_multi, os.path.getsize(p_multi), "2026-12-10T10:00:00Z"),
        )
        sid_multi = cur.lastrowid

        old_cap = memory.DIGEST_CAP
        old_call = memory._call
        memory.DIGEST_CAP = 1200  # forces multiple pieces
        calls = []

        def fake_call_chunk(hub, row, system, prompt, cfg, spent):
            calls.append(prompt)
            if len(calls) == 1:
                collar.set_collar(hub, "peer-1", {"mode": "AIRLOCK_1BIT"})
            return "GIST: piece one\nDONE\n- t: did work\n  m: 1\n  q: Ask 0 aaaaaaaaaaaaaa\n"

        memory._call = fake_call_chunk
        self.addCleanup(setattr, memory, "DIGEST_CAP", old_cap)
        self.addCleanup(setattr, memory, "_call", old_call)

        res = memory.tick(self.hub)
        self.assertEqual(res["state"], "skipped")
        self.assertEqual(len(calls), 1)  # piece 2 was NEVER submitted to the external writer!
        self.assertIsNone(self.hub.s.one("SELECT summary FROM memory_sessions WHERE id=?", (sid_multi,))["summary"])

        # Part B: rewrite_memory filters redacted prior project memory BEFORE sending to external writer!
        cur_b = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,created_at,done_at) "
            "VALUES('alpha','blind-1','claude','claude-sonnet-4-5','sid-f12-b',?,'cleared','done','s','2026-12-10T10:00:00Z','2026-12-10T10:01:00Z')",
            (p_multi,),
        )
        b_sid = cur_b.lastrowid
        # Store memory BEFORE sealing blind-1
        memory.store_memory(
            self.hub.s, "alpha",
            f"NOW\n- SECRET_PRIOR_MEM_F12 [#{b_sid}]\n- PUBLIC_PRIOR_MEM_F12\n",
            "seed", source_agent="lead-1",
        )
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})

        writer_prompts = []

        def capture_writer(hub, row, system, prompt, cfg, spent):
            writer_prompts.append(prompt)
            return f"NOW\n- Fresh public fact [#{row['id']}]\n"

        memory._call = capture_writer
        gen_before = collar.generation(self.hub)
        lead_row = {"id": 999, "project": "alpha", "agent": "lead-1", "provider": "claude",
                    "account": "acct-1", "created_at": "2026-12-10T10:10:00Z"}
        outline = {"sections": [{"h": "DONE", "points": [{"t": "Fresh public fact", "m": [1], "q": "Fresh"}]}]}
        memory.rewrite_memory(self.hub, lead_row, outline, memory.settings(self.hub.s), {}, expected_gen=gen_before)
        self.assertEqual(len(writer_prompts), 1)
        self.assertNotIn("SECRET_PRIOR_MEM_F12", writer_prompts[0])

        # Part C: store_memory aborts commit when collar generation changed!
        stale_gen = collar.generation(self.hub)
        collar.set_collar(self.hub, "trig-1", {"mode": "BLIND_UI"})
        self.assertGreater(collar.generation(self.hub), stale_gen)
        self.assertFalse(memory.store_memory(self.hub.s, "alpha", "NOW\n- stale write\n", "race", expected_gen=stale_gen))

    def test_46_f13_nodes_wiki_brief_redaction_and_memory_heading_redaction(self):
        secret_talk = "SECRET_WIKI_TALK_F13"
        secret_note = "SECRET_WIKI_NOTE_F13"
        secret_head = "SECRET_MEM_HEADING_F13"
        blind_path = os.path.join(self.tmp.name, "f13_blind.jsonl")
        _write_claude_transcript(blind_path, f"Ask {secret_talk}", f"Said {secret_talk}")
        self.hub.transcript_of = lambda a: blind_path if a["id"] == "blind-1" else None
        self.hub.add_note({"from": "blind-1", "project": "alpha", "text": secret_note})

        cur_b = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,created_at,done_at) "
            "VALUES('alpha','blind-1','claude','claude-sonnet-4-5','sid-f13',?,'cleared','done','s','2026-12-10T10:00:00Z','2026-12-10T10:01:00Z')",
            (blind_path,),
        )
        b_sid = cur_b.lastrowid
        memory.store_memory(
            self.hub.s, "alpha",
            f"## NOW\n## {secret_head} [#{b_sid}]\n- secret line [#{b_sid}]\n",
            "seed", source_agent="lead-1",
        )
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-f13"})

        # Direct nodes.wiki() and nodes.brief() MUST redact live exchanges, notes, AND custom/cited memory headings!
        w = nodes.wiki(self.hub, "alpha")
        raw_w = json.dumps(w)
        self.assertNotIn(secret_talk, raw_w)
        self.assertNotIn(secret_note, raw_w)
        self.assertNotIn(secret_head, raw_w)
        self.assertIn("## NOW", w["memory"]["text"])
        self.assertIn("## [BLINDED]", w["memory"]["text"])

        br = nodes.brief(self.hub, "alpha", "tasker")
        self.assertNotIn(secret_talk, br)
        self.assertNotIn(secret_note, br)
        self.assertNotIn(secret_head, br)

        # brief_if_new for a fresh seat never leaks blind-1's transcript/notes/memory
        self.hub.s.add_agent({
            "id": "alpha-tasker", "project": "alpha", "title": "Tasker", "provider": "claude",
            "account": "acct-1", "model": "claude-haiku-5-5", "mode": "terminal",
            "cwd": self.tmp.name, "state": "idle", "last_activity": None,
        })
        nodes.set_seat(self.hub, "alpha", "tasker", {"agent": "alpha-tasker"})
        self.assertTrue(nodes.brief_if_new(self.hub, self.hub.s.agent("alpha-tasker")))
        brief_msgs = self.hub.s.messages(agent="alpha-tasker")
        self.assertEqual(len(brief_msgs), 1)
        for s in (secret_talk, secret_note, secret_head):
            self.assertNotIn(s, brief_msgs[0]["body"])

    def test_47_f14_cancel_message_and_broadcast_view_redacted(self):
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-f14"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-f14"})
        secret_msg = "SECRET_CANCEL_MSG_F14"
        secret_bc = "SECRET_BROADCAST_REPLY_F14"
        r = self.hub.send({"from": "blind-1", "to": "blind-2", "body": secret_msg})
        mid = r["message"]["id"]

        # POST /api/messages/<id>/cancel redacts response for owner!
        st, cancelled = self._req("POST", f"/api/messages/{mid}/cancel", {})
        self.assertEqual(st, 200)
        self.assertEqual(cancelled["body"], "[BLINDED]")
        self.assertNotIn(secret_msg, json.dumps(cancelled))

        # Broadcast view & /api/broadcasts & /api/brief redact replies/errors from redacted panels!
        m_bc, _ = self.hub.s.enqueue("blind-1", "pre-seal bc", frm="owner")
        self.hub.s.x("UPDATE messages SET state='done', reply=?, error=? WHERE id=?", (secret_bc, "ERR_" + secret_bc, m_bc["id"]))
        self.hub.s.x(
            "INSERT INTO broadcasts(id,idem,kind,body,from_agent,project,close,messages,created_at) "
            "VALUES('b-f14','b-f14','message','hi','owner','alpha',0,?,'2026-12-10T10:00:00Z')",
            (json.dumps([{"agent": "blind-1", "message": m_bc["id"]}]),),
        )
        row = self.hub.s.one("SELECT * FROM broadcasts WHERE id='b-f14'")
        bv = fleet.broadcast_view(self.hub, row)
        self.assertEqual(bv["agents"][0]["reply"], "[BLINDED]")
        self.assertEqual(bv["agents"][0]["error"], "[BLINDED]")
        self.assertNotIn(secret_bc, json.dumps(bv))
        st_b, b_http = self._req("GET", "/api/broadcasts")
        self.assertEqual(st_b, 200)
        self.assertNotIn(secret_bc, json.dumps(b_http))
        st_br, br_http = self._req("GET", "/api/brief")
        self.assertEqual(st_br, 200)
        self.assertNotIn(secret_bc, json.dumps(br_http))
        # Verified same-group peer CAN see the broadcast reply
        bv_grp = fleet.broadcast_view(self.hub, row, viewer="blind-2", viewer_verified=True)
        self.assertEqual(bv_grp["agents"][0]["reply"], secret_bc)

    def test_48_f15_uploads_provenance_enforces_collar_redaction_on_get(self):
        # Upload PNG as blind-1 BEFORE sealing, then seal blind-1 + blind-2 into group g-f15
        payload = b"\x89PNG\r\n\x1a\nSECRET_IMAGE_BYTES_F15"
        st_u, up = self._req("POST", "/api/uploads", raw_bytes=payload, agent="blind-1",
                             extra_headers={"Content-Type": "image/png"})
        self.assertEqual(st_u, 200)
        uid = up["id"]

        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-f15"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-f15"})

        # Owner AND outsider peer-1 CANNOT fetch blind-1's upload bytes even when knowing `uid`!
        st_own, body_own = self._req("GET", f"/api/uploads/{uid}")
        self.assertEqual(st_own, 403)
        self.assertNotIn(b"SECRET_IMAGE_BYTES_F15", body_own if isinstance(body_own, bytes) else json.dumps(body_own).encode())
        st_peer, body_peer = self._req("GET", f"/api/uploads/{uid}", agent="peer-1")
        self.assertEqual(st_peer, 403)
        self.assertNotIn(b"SECRET_IMAGE_BYTES_F15", body_peer if isinstance(body_peer, bytes) else json.dumps(body_peer).encode())

        # Verified same-group peer blind-2 CAN fetch the bytes!
        st_grp, body_grp = self._req("GET", f"/api/uploads/{uid}", agent="blind-2")
        self.assertEqual(st_grp, 200)
        self.assertEqual(body_grp, payload)

    def test_49_f16_http_fieldnotes_set_path_owner_only_and_confined(self):
        proj_dir = os.path.join(self.tmp.name, "proj_alpha_http")
        outside_dir = os.path.join(self.tmp.name, "outside_http")
        os.makedirs(proj_dir, exist_ok=True)
        os.makedirs(outside_dir, exist_ok=True)
        self.hub.s.x("UPDATE projects SET match=? WHERE id='alpha'", (json.dumps({"cwd": proj_dir}),))

        # Verified agent lead-1 CANNOT redirect fieldnotes via HTTP set_path (409)!
        st_ag, _ = self._req("POST", "/api/fieldnotes", {
            "project": "alpha", "set_path": os.path.join(proj_dir, "hijack.md"),
        }, agent="lead-1")
        self.assertEqual(st_ag, 409)

        # Owner CANNOT redirect fieldnotes outside project dir (409)!
        st_out, _ = self._req("POST", "/api/fieldnotes", {
            "project": "alpha", "set_path": os.path.join(outside_dir, "escape.md"),
        })
        self.assertEqual(st_out, 409)

        # Owner CAN set an in-project path and append cleanly
        good_p = os.path.join(proj_dir, "ETHNOGRAPHIC_FIELDNOTES.md")
        st_ok, res_ok = self._req("POST", "/api/fieldnotes", {
            "project": "alpha", "set_path": good_p,
        })
        self.assertEqual(st_ok, 200)
        self.assertEqual(res_ok["path"], os.path.realpath(good_p))
        st_ap, res_ap = self._req("POST", "/api/fieldnotes", {
            "project": "alpha", "text": "F16 verified entry",
        }, agent="lead-1")
        self.assertEqual(st_ap, 200)
        self.assertEqual(res_ap["entry"], 1)

    def test_50_owner_client_compat_token_and_cookie_across_routes_and_ws(self):
        # Mandatory V5 compatibility invariant: X-Switchboard-Owner-Token header AND HttpOnly SameSite=Strict
        # sb_owner cookie authenticate local non-agent owner calls across /api/auth, /api/overview,
        # /api/notifications, POST /api/focus, and WS /ws/agents/*, while rejecting unauth/agents/blinded.
        tok = self.hub.owner_token
        tok_hdr = {barrier.OWNER_TOKEN_HEADER: tok}

        # 1. Exchange token via POST /api/auth -> HttpOnly SameSite=Strict sb_owner cookie
        st_a, res_a, hdrs_a = self._raw_req("POST", "/api/auth", body={"token": tok})
        self.assertEqual(st_a, 200)
        self.assertTrue(res_a["ok"])
        sc = hdrs_a.get("Set-Cookie") or ""
        self.assertIn(f"{barrier.OWNER_COOKIE}={tok}", sc)
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        cookie_hdr = {"Cookie": sc.split(";", 1)[0]}

        # 2. Both header and cookie authenticate GET /api/overview, GET /api/notifications, POST /api/focus
        for auth_hdr in (tok_hdr, cookie_hdr):
            st_ov, ov, _ = self._raw_req("GET", "/api/overview", headers=auth_hdr)
            self.assertEqual(st_ov, 200)
            self.assertIn("agents", ov)
            st_n, notifs, _ = self._raw_req("GET", "/api/notifications", headers=auth_hdr)
            self.assertEqual(st_n, 200)
            self.assertIn("items", notifs)
            st_f, foc, _ = self._raw_req("POST", "/api/focus", body={"agent": "lead-1"}, headers=auth_hdr)
            self.assertEqual(st_f, 200)
            self.assertEqual(foc["agent"], "lead-1")

            # WS /ws/agents/lead-1 passes owner auth (returns 400 only because no Sec-WebSocket-Key upgrade header)
            st_ws, _, _ = self._raw_req("GET", "/ws/agents/lead-1?start=0", headers=auth_hdr)
            self.assertEqual(st_ws, 400)

        # 3. Unauthenticated calls refused (409 API, 403 WS)
        self.assertEqual(self._raw_req("GET", "/api/overview")[0], 409)
        self.assertEqual(self._raw_req("GET", "/api/notifications")[0], 409)
        self.assertEqual(self._raw_req("POST", "/api/focus", body={"agent": "lead-1"})[0], 409)
        self.assertEqual(self._raw_req("GET", "/ws/agents/lead-1?start=0")[0], 403)

        # 4. Agent carrying valid owner token is STILL refused on /api/auth (403), /api/focus (409), WS (403)
        st_ag_auth, _ = self._req("POST", "/api/auth", {"token": tok}, agent="lead-1", extra_headers=tok_hdr)
        self.assertEqual(st_ag_auth, 403)
        st_ag_foc, _ = self._req("POST", "/api/focus", {"agent": "lead-1"}, agent="lead-1", extra_headers=tok_hdr)
        self.assertEqual(st_ag_foc, 409)
        st_ag_ws, _ = self._req("GET", "/ws/agents/lead-1?start=0", agent="lead-1", extra_headers=tok_hdr)
        self.assertEqual(st_ag_ws, 403)

        # 5. Blinded/collared panel WS is refused 409 even with valid owner token/cookie
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        for auth_hdr in (tok_hdr, cookie_hdr):
            st_bws, _, _ = self._raw_req("GET", "/ws/agents/blind-1?start=0", headers=auth_hdr)
            self.assertEqual(st_bws, 409)

    def test_51_f04_toctou_media_and_upload_blocked_when_sealed_during_body_read(self):
        from switchboard import ingine

        # Reproduce exact REF_V4C_SHARD1 TOCTOU probe on BOTH /api/omni/upload AND /api/uploads:
        # Verified maintainer sb-dev child process starts POST while OPEN, pauses mid-body-read while
        # sealed to AIRLOCK_1BIT, then transmits remaining bytes -> MUST fail HTTP 409 with ZERO saved files!
        child_script = (
            "import socket, sys\n"
            "port = int(sys.argv[1])\n"
            "endpoint = sys.argv[2]\n"
            "extra_hdr = sys.argv[3]\n"
            "payload = b'\\x89PNG\\r\\n\\x1a\\nTOCTOU_PAYLOAD_F04'\n"
            "s = socket.create_connection(('127.0.0.1', port), timeout=10)\n"
            "head = ("
            "  f'POST {endpoint} HTTP/1.1\\r\\n'"
            "  f'Host: 127.0.0.1:{port}\\r\\n'"
            "  f'Content-Type: image/png\\r\\n'"
            "  f'{extra_hdr}'"
            "  f'Content-Length: {len(payload)}\\r\\n'"
            "  f'Connection: close\\r\\n\\r\\n'"
            ").encode('ascii')\n"
            "sys.stdout.write('READY\\n'); sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "s.sendall(head + payload[:4])\n"
            "sys.stdout.write('SENT_HEAD\\n'); sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "s.sendall(payload[4:])\n"
            "resp = b''\n"
            "while True:\n"
            "    ch = s.recv(4096)\n"
            "    if not ch: break\n"
            "    resp += ch\n"
            "s.close()\n"
            "sys.stdout.write(resp.split(b'\\r\\n', 1)[0].decode('ascii', 'replace') + '\\n')\n"
            "sys.stdout.flush()\n"
        )
        for endpoint, extra_hdr in (
            ("/api/omni/upload?project=switchboard&agent=omni", "X-Media-Type: image/png\r\n"),
            ("/api/uploads", ""),
        ):
            collar.set_collar(self.hub, "sb-dev", {"mode": "OPEN"})
            media_dir = os.path.join(ingine.media_root(), ".index")
            up_dir = storemod.UPLOADS
            before_med = set(os.listdir(media_dir)) if os.path.isdir(media_dir) else set()
            before_up = set(os.listdir(up_dir)) if os.path.isdir(up_dir) else set()

            env = {k: v for k, v in os.environ.items() if not k.startswith("SB_")}
            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", child_script, str(self.port), endpoint, extra_hdr],
                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "READY")
                self.hub.register_agent_pid("sb-dev", proc.pid)
                proc.stdin.write("SEND_HEAD\n")
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), "SENT_HEAD")
                time.sleep(0.15)
                # Seal sb-dev while hub handler is blocked inside self.rfile.read(n)!
                collar.set_collar(self.hub, "sb-dev", {"mode": "AIRLOCK_1BIT"})
                proc.stdin.write("SEND_REST\n")
                proc.stdin.flush()
                status_line = proc.stdout.readline().strip()
                proc.wait(timeout=10)
            finally:
                self.hub.unregister_agent_pid(proc.pid)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for fh in (proc.stdin, proc.stdout, proc.stderr):
                    if fh:
                        fh.close()

            self.assertIn(" 409 ", status_line, f"{endpoint} returned {status_line!r}")
            after_med = set(os.listdir(media_dir)) if os.path.isdir(media_dir) else set()
            after_up = set(os.listdir(up_dir)) if os.path.isdir(up_dir) else set()
            self.assertEqual(after_med, before_med, f"{endpoint} leaked media file after seal")
            self.assertEqual(after_up, before_up, f"{endpoint} leaked upload file after seal")

    def test_52_f07_blind_ui_queue_reason_scrubs_terminal_exhaustion_text(self):
        secret_line = "SECRET_TERMINAL_LINE_XYZ_F07"
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        self.hub.s.enqueue("blind-1", "queued task", frm="owner")

        old_ex = self.hub.agent_exhausted
        self.hub.agent_exhausted = lambda a, use=None: (
            {"kind": "out_of_context", "reason": secret_line} if a["id"] == "blind-1" else None
        )
        self.addCleanup(setattr, self.hub, "agent_exhausted", old_ex)

        # Part A: terminals.tick() redacts exhaustion reason BEFORE persisting into messages.error
        self.hub.t.tick()
        av = self.hub.agent_view(self.hub.s.agent("blind-1"), viewer=None, viewer_verified=False)
        self.assertEqual(av["exhausted"]["reason"], "[BLINDED]")
        self.assertEqual(av["queue_reason"], "out of context: [BLINDED]")
        self.assertNotIn(secret_line, json.dumps(av))
        raw_err = self.hub.s.one("SELECT error FROM messages WHERE to_agent='blind-1' AND state='queued'")["error"]
        self.assertNotIn(secret_line, raw_err or "")

        # Part B: Even if a raw exhaustion/dialog/arbitrary error was stored BEFORE BLIND_UI took effect,
        # agent_view() MUST scrub queue_reason for BLIND_UI panels!
        for raw_msg, expect in (
            (f"waiting: out of context: {secret_line}", "out of context: [BLINDED]"),
            (f"waiting: out of tokens: {secret_line}", "out of tokens: [BLINDED]"),
            (f"waiting: the CLI asks about {secret_line}; answer it in the terminal", "waiting for input"),
            (f"waiting: unsent text in its composer: '{secret_line}'", "unsent text in its composer"),
            (f"checking delivery: {secret_line}", "[BLINDED]"),
            ("waiting: the agent is paused; unpause it to deliver", "the agent is paused; unpause it to deliver"),
        ):
            self.hub.s.x("UPDATE messages SET error=? WHERE to_agent='blind-1' AND state='queued'", (raw_msg,))
            av2 = self.hub.agent_view(self.hub.s.agent("blind-1"), viewer=None, viewer_verified=False)
            self.assertEqual(av2["queue_reason"], expect)
            self.assertNotIn(secret_line, av2["queue_reason"] or "")

    def test_53_f08_f09a_inbound_trigger_preserves_sterile_through_enqueue_reply_claim_and_render(self):
        collar.set_collar(self.hub, "trig-1", {"mode": "TRIGGER_ONLY", "trigger_spec": {"allowed_ids": ["go"]}})
        self.hub.s.set_agent("trig-1", mode="managed", provider="codex")

        # 1. OPEN sender -> TRIGGER_ONLY recipient returns sterile_egress=True & sterile_inbound=True
        chk = collar.check_send(self.hub, "lead-1", "trig-1", "BIT:1", is_owner=False)
        self.assertTrue(chk["sterile_egress"])
        self.assertTrue(chk["sterile_inbound"])

        # 2. Direct Store.enqueue (with default sterile=False) preserves sterile=1 for inbound-only trigger
        m_dir, _ = self.hub.s.enqueue("trig-1", "TRIGGER:go", frm="lead-1", idem="f08-direct")
        self.assertEqual(m_dir["sterile"], 1)

        # 3. runner.route_replies from OPEN peer back to TRIGGER_ONLY recipient queues verbatim BIT:1 with sterile=1!
        orig = {"id": "m-f08a-req", "from_agent": "trig-1", "is_reply": 0, "wait_reply": 0, "hop": 1}
        self.hub.r.route_replies(self.hub.s.agent("lead-1"), [orig], "BIT:1")
        queued_replies = self.hub.s.q(
            "SELECT * FROM messages WHERE to_agent='trig-1' AND from_agent='lead-1' AND is_reply=1"
        )
        self.assertEqual(len(queued_replies), 1)
        self.assertEqual(queued_replies[0]["body"], "BIT:1")
        self.assertEqual(queued_replies[0]["sterile"], 1)

        # 4. Pre-collar sterile=0 BIT:1 row gets upgraded to sterile=1 at _claim_queued_batch and delivered solo byte-exact
        self.hub.s.x("DELETE FROM messages WHERE to_agent='trig-1'")
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,created_at,hop,is_reply,sterile) "
            "VALUES('m-pre-trig-1','trig-1','lead-1','BIT:1','queued','2026-12-10T00:00:00Z',0,0,0)"
        )
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,created_at,hop,is_reply,sterile) "
            "VALUES('m-pre-trig-2','trig-1','owner','owner ordinary','queued','2026-12-10T00:00:01Z',0,0,0)"
        )
        written_in = []

        class FakeStdin:
            def write(self, b):
                written_in.append(b.decode("utf-8"))
            def flush(self):
                pass
            def close(self):
                pass

        class FakeProc:
            pid = os.getpid()
            stdin = FakeStdin()
            def poll(self):
                return 0

        old_popen = runner.subprocess.Popen
        runner.subprocess.Popen = lambda *a, **kw: FakeProc()
        self.addCleanup(setattr, runner.subprocess, "Popen", old_popen)

        self.hub.r.start_turn(self.hub.s.agent("trig-1"))
        self.assertEqual(written_in, ["BIT:1"])  # solo & byte-exact, NOT batched with owner ordinary or switchboard_note!
        self.assertEqual(self.hub.s.message("m-pre-trig-1")["sterile"], 1)
        self.assertEqual(self.hub.s.message("m-pre-trig-2")["state"], "queued")

    def test_54_f09b_managed_inject_claims_before_write_and_reserves_sterile_for_dedicated_turn(self):
        self.hub.s.set_agent("peer-1", mode="managed", provider="claude")
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})

        states_at_write = []

        class SpyPipe:
            closed = False
            def __init__(self, store, watch_mid):
                self.store = store
                self.watch_mid = watch_mid
                self.writes = []
            def write(self, b):
                self.writes.append(b)
                if self.watch_mid:
                    states_at_write.append(self.store.message(self.watch_mid)["state"])
            def flush(self):
                pass

        # Active ordinary turn on peer-1
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,pid,created_at,hop,is_reply,sterile) "
            "VALUES('m-active-ord','peer-1','owner','running','delivering','t-ord',?,'2026-12-10T00:00:00Z',0,0,0)",
            (os.getpid(),),
        )

        # 1. Cancelled row between enqueue and inject(stale_snapshot) MUST NOT write to pipe!
        m_canc, _ = self.hub.s.enqueue("peer-1", "to cancel", frm="owner", idem="f09b-canc")
        stale_snap = dict(m_canc)
        self.hub.cancel_message(m_canc["id"])
        pipe1 = SpyPipe(self.hub.s, m_canc["id"])
        self.hub.r._stdin = {"t-ord": pipe1}
        self.assertFalse(self.hub.r.inject(stale_snap))
        self.assertEqual(pipe1.writes, [])

        # 2. Sterile row MUST be reserved for a dedicated turn (refused by inject, ZERO pipe writes!)
        m_ster, _ = self.hub.s.enqueue("peer-1", "BIT:1", frm="blind-1", idem="f09b-ster", sterile=True)
        self.assertFalse(self.hub.r.inject(m_ster))
        self.assertEqual(pipe1.writes, [])
        self.assertEqual(self.hub.s.message(m_ster["id"])["state"], "queued")

        # 3. Ordinary row IS claimed ('delivering') BEFORE pipe.write runs!
        m_ok, _ = self.hub.s.enqueue("peer-1", "follow up", frm="owner", idem="f09b-ok")
        pipe2 = SpyPipe(self.hub.s, m_ok["id"])
        self.hub.r._stdin = {"t-ord": pipe2}
        self.assertTrue(self.hub.r.inject(m_ok))
        self.assertEqual(states_at_write, ["delivering"])
        self.assertEqual(len(pipe2.writes), 1)

        # 4. Active STERILE turn is NEVER injectable by ordinary rows!
        self.hub.s.x("UPDATE messages SET state='done' WHERE turn_id='t-ord'")
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,pid,created_at,hop,is_reply,sterile) "
            "VALUES('m-active-st','peer-1','blind-1','BIT:0','delivering','t-ster',?,'2026-12-10T00:00:01Z',0,0,1)",
            (os.getpid(),),
        )
        pipe3 = SpyPipe(self.hub.s, None)
        self.hub.r._stdin = {"t-ster": pipe3}
        self.assertIsNone(self.hub.r.injectable_turn("peer-1"))
        m_ord2, _ = self.hub.s.enqueue("peer-1", "ordinary after sterile", frm="owner", idem="f09b-ord2")
        self.assertFalse(self.hub.r.inject(m_ord2))
        self.assertEqual(pipe3.writes, [])

    def test_55_f10a_f10b_f10c_interrupt_batch_enter_and_expiry_atomicity(self):
        # F10a: runner.interrupt() rechecks logic_only_lock under _COLLAR_LOCK before Escape/kill
        self.hub.s.set_agent("blind-1", mode="observed", pane="%77", state="busy")
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,pid,created_at,hop,is_reply,sterile) "
            "VALUES('m-f10a','blind-1','owner','work','delivering','p-f10a',?,'2026-12-10T00:00:00Z',0,0,0)",
            (os.getpid(),),
        )
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-f10a"})
        tmux_calls = []
        old_run = runner.subprocess.run
        runner.subprocess.run = lambda argv, **kw: tmux_calls.append(argv)
        self.addCleanup(setattr, runner.subprocess, "run", old_run)
        with self.assertRaises(PermissionError):
            self.hub.r.interrupt("blind-1")
        self.assertEqual(tmux_calls, [])
        self.assertEqual(self.hub.s.message("m-f10a")["state"], "delivering")

        # F10b: terminals._confirm() late Enter retry rechecks ALL rows in shared batch, even if sibling already failed!
        self.hub.s.set_agent("blind-2", mode="terminal", provider="claude", session_id=None)
        old_ts = "2020-01-01T00:00:00Z"  # past CONFIRM_S
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,delivered_at,created_at,hop,is_reply,sterile) "
            "VALUES('m-b-peer','blind-2','peer-1','peer prose','delivering','pty-batch-f10b',?,?,'0',0,0)",
            (old_ts, old_ts),
        )
        self.hub.s.x(
            "INSERT INTO messages(id,to_agent,from_agent,body,state,turn_id,delivered_at,created_at,hop,is_reply,sterile) "
            "VALUES('m-b-owner','blind-2','owner','owner msg','delivering','pty-batch-f10b',?,?,'0',0,0)",
            (old_ts, old_ts),
        )
        # Seal blind-2 (NOT locked -> owner row passes individually, peer-1 row FAILS!)
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT"})

        class BatchSpyTerm:
            alive = True
            last_output = 0.0
            def __init__(self):
                self.writes = []
            def view(self):
                return True, False, "[sb batch f10b: 2 messages"
            def dialog(self):
                return None
            def steady_for(self):
                return 30.0
            def text(self):
                return ""
            def write(self, data):
                self.writes.append(data)

        bt = BatchSpyTerm()
        old_term = self.hub.t.term
        self.hub.t.term = lambda aid: bt if aid == "blind-2" else None
        self.addCleanup(setattr, self.hub.t, "term", old_term)

        self.hub.t._confirm()
        # Neither the peer-1 row nor the owner row may press Enter for a batch containing disallowed peer-1 text!
        self.assertEqual(bt.writes, [])

        # F10c: inbox.expire() cannot overwrite an already-answered or cancelled gone-agent decision
        from switchboard import inbox
        self.hub.s.add_agent({
            "id": "gone-ag", "project": "alpha", "title": "Gone", "provider": "claude",
            "account": "acct-1", "mode": "terminal", "cwd": self.tmp.name, "state": "stopped", "gone": 1,
        })
        self.hub.s.x(
            "INSERT INTO decisions(id,project,agent,question,options,state,created_at) "
            "VALUES('d-f10c-ans','alpha','gone-ag','Q1?','[\"yes\"]','open','2026-12-10T00:00:00Z')"
        )
        # Simulate race: decisions(open_only=True) returns d-f10c-ans, then hub.answer resolves it before expire writes
        orig_decs = self.hub.s.decisions

        def racing_decisions(project=None, open_only=False):
            rows = orig_decs(project=project, open_only=open_only)
            if open_only and any(r["id"] == "d-f10c-ans" for r in rows):
                self.hub.answer("d-f10c-ans", "yes", by="owner")
            return rows

        self.hub.s.decisions = racing_decisions
        self.addCleanup(setattr, self.hub.s, "decisions", orig_decs)
        inbox.expire(self.hub)
        d_after = self.hub.s.decision("d-f10c-ans")
        self.assertEqual(d_after["state"], "answered")
        self.assertEqual(d_after["answer"], "yes")

    def test_56_f11_nested_outer_tx_plus_enqueue_zero_lock_order_inversions(self):
        # Instrument BOTH collar._COLLAR_LOCK and store.lock to detect ANY first-time acquisition of
        # _COLLAR_LOCK while already holding store.lock across outer tx() + Store.enqueue() AND concurrent stress!
        tls = threading.local()
        inversions = []

        class TrackedRLock:
            def __init__(self, real, name):
                self._real = real
                self._name = name
            def acquire(self, blocking=True, timeout=-1):
                cd = getattr(tls, "collar", 0)
                sd = getattr(tls, "store", 0)
                if self._name == "collar" and cd == 0 and sd > 0:
                    inversions.append((threading.get_ident(), cd, sd))
                ok = self._real.acquire(blocking, timeout) if timeout != -1 else self._real.acquire(blocking)
                if ok:
                    setattr(tls, self._name, getattr(tls, self._name, 0) + 1)
                return ok
            def release(self):
                setattr(tls, self._name, max(0, getattr(tls, self._name, 0) - 1))
                return self._real.release()
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *a):
                self.release()
                return False

        orig_c = collar._COLLAR_LOCK
        orig_s = self.hub.s.lock
        collar._COLLAR_LOCK = TrackedRLock(orig_c, "collar")
        self.hub.s.lock = TrackedRLock(orig_s, "store")
        self.addCleanup(setattr, collar, "_COLLAR_LOCK", orig_c)
        self.addCleanup(setattr, self.hub.s, "lock", orig_s)

        # 1. Exact supported nested outer-tx rollback + commit pattern (from test_core)
        with self.assertRaises(RuntimeError):
            with self.hub.s.tx():
                self.hub.s.enqueue("lead-1", "tx one", idem="f11-1")
                self.hub.s.enqueue("peer-1", "tx two", idem="f11-2")
                raise RuntimeError("rollback")
        self.assertEqual(self.hub.s.messages(agent="lead-1"), [])
        with self.hub.s.tx():
            self.hub.s.enqueue("lead-1", "tx committed", idem="f11-3")
        self.assertEqual(len(self.hub.s.messages(agent="lead-1")), 1)

        # 2. Concurrent multi-threaded stress mixing outer tx()+enqueue(), collar.set_collar(), and Hub.send()
        errs = []

        def t_nested():
            try:
                for i in range(15):
                    with self.hub.s.tx():
                        self.hub.s.enqueue("lead-1", f"nested-{i}", idem=f"f11-n-{i}")
            except Exception as e:
                errs.append(e)

        def t_collar():
            try:
                for i in range(15):
                    collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI" if i % 2 else "OPEN"})
            except Exception as e:
                errs.append(e)

        threads = [threading.Thread(target=t_nested), threading.Thread(target=t_collar)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive())
        self.assertEqual(errs, [])
        self.assertEqual(inversions, [], f"detected lock-order inversions: {inversions}")

    def test_57_f12a_f12b_writer_retry_failover_abort_and_in_transaction_generation_checks(self):
        # F12a Part 1: _call_claude aborts BEFORE trying second Claude account if panel is sealed during first retry
        attempts = []
        old_call_on = memory._call_on
        old_accts = discovery.accounts

        def fake_accts():
            return [
                {"name": "acct-1", "kind": "claude", "email": "", "config_dir": ""},
                {"name": "acct-2", "kind": "claude", "email": "", "config_dir": ""},
            ]

        def fake_call_on(acct, system, prompt, cfg, spent):
            attempts.append(acct)
            if acct == "acct-1":
                collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT"})
                raise RuntimeError("exit 1: OAuth token expired, please log in")
            return "MUST_NOT_RUN"

        discovery.accounts = fake_accts
        memory._call_on = fake_call_on
        self.addCleanup(setattr, discovery, "accounts", old_accts)
        self.addCleanup(setattr, memory, "_call_on", old_call_on)

        gen0 = collar.generation(self.hub)
        row = {"project": "alpha", "agent": "peer-1", "provider": "claude", "account": "acct-1"}
        with self.assertRaises(memory._CollarRedactedAbort):
            memory._call(self.hub, row, "SYS", "PROMPT", memory.settings(self.hub.s), {}, expected_gen=gen0)
        self.assertEqual(attempts, ["acct-1"])  # acct-2 was NEVER called!

        # F12a Part 2: _call provider failover aborts BEFORE calling next provider if generation advances
        collar.set_collar(self.hub, "peer-1", {"mode": "OPEN"})
        failover_called = []
        old_cc = memory._call_claude
        old_ca = memory._call_antigravity

        def fail_claude(hub, row, system, prompt, cfg, spent, **kw):
            collar.set_collar(hub, "trig-1", {"mode": "BLIND_UI"})  # bumps generation
            raise ConnectionError("claude unavailable")

        memory._call_claude = fail_claude
        memory._call_antigravity = lambda *a, **kw: failover_called.append("agy") or "bad"
        self.addCleanup(setattr, memory, "_call_claude", old_cc)
        self.addCleanup(setattr, memory, "_call_antigravity", old_ca)
        gen1 = collar.generation(self.hub)
        with self.assertRaises(memory._CollarRedactedAbort):
            memory._call(self.hub, row, "SYS", "PROMPT", memory.settings(self.hub.s), {}, expected_gen=gen1)
        self.assertEqual(failover_called, [])

        # F12b Part 1: store_memory checks collar.generation INSIDE an active SQLite transaction (in_transaction=True)
        in_tx_observations = []
        orig_gen = collar.generation

        def spy_gen(h):
            in_tx_observations.append(self.hub.s.db.in_transaction)
            return orig_gen(h)

        collar.generation = spy_gen
        self.addCleanup(setattr, collar, "generation", orig_gen)
        cur_g = orig_gen(self.hub)
        self.assertTrue(memory.store_memory(self.hub.s, "alpha", "NOW\n- clean\n", "f12b", expected_gen=cur_g))
        self.assertTrue(in_tx_observations and all(in_tx_observations))

        # F12b Part 2: non-success tick outcomes (capped / failed / skipped) wipe transcript-derived fields if gen changed!
        p_tx = os.path.join(self.tmp.name, "f12b_cap.jsonl")
        _write_claude_transcript(p_tx, "SECRET_F12B_ASK " + ("x" * 2000), "SECRET_F12B_ANS " + ("y" * 2000))
        cur_s = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,start,size,created_at) "
            "VALUES('alpha','lead-1','claude','claude-sonnet-4-5','sid-f12b-cap',?,'cleared','pending',0,?,?)",
            (p_tx, os.path.getsize(p_tx), "2026-12-10T10:00:00Z"),
        )
        msid = cur_s.lastrowid
        memory.set_settings(self.hub.s, {"daily_cap": 0})
        orig_dlg = memory.dialogue

        def racing_dialogue(*a, **kw):
            entries = orig_dlg(*a, **kw)
            # Advance collar generation mid-tick while tick is going to take the 'capped' branch!
            collar.set_collar(self.hub, "trig-1", {"mode": "AIRLOCK_1BIT"})
            return entries

        memory.dialogue = racing_dialogue
        self.addCleanup(setattr, memory, "dialogue", orig_dlg)
        collar.generation = orig_gen  # restore spy before tick
        res = memory.tick(self.hub)
        self.assertEqual(res["state"], "skipped")
        persisted = self.hub.s.one("SELECT first_ask, last_ask, last_said, last_tail FROM memory_sessions WHERE id=?", (msid,))
        self.assertEqual(dict(persisted), {"first_ask": None, "last_ask": None, "last_said": None, "last_tail": None})

    def test_58_f13a_f13b_unresolved_heading_redaction_and_queued_brief_reprojection(self):
        # F13a: unrecognized heading with unresolved numeric citation [#999999] AND uncited line when only a
        # redacted note exists MUST BOTH be redacted!
        self.hub.add_note({"from": "blind-1", "project": "alpha", "text": "SECRET_ONLY_NOTE_F13A"})
        cur_open = self.hub.s.x(
            "INSERT INTO memory_sessions(project,agent,provider,model,session_id,path,why,state,summary,created_at,done_at) "
            "VALUES('alpha','lead-1','claude','claude-sonnet-4-5','sid-f13a-ok',?,'cleared','done','ok','2026-12-10T10:00:00Z','2026-12-10T10:01:00Z')",
            (os.path.join(self.tmp.name, "none.jsonl"),),
        )
        open_sid = cur_open.lastrowid
        memory.store_memory(
            self.hub.s, "alpha",
            f"## NOW\n## SECRET_UNRESOLVED_HEADING [#999999]\n- SECRET_UNCITED_LINE\n- PUBLIC_VERIFIED [#{open_sid}]\n",
            "seed",
        )
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        mv = memory.view(self.hub, "alpha", viewer=None, viewer_verified=False)
        self.assertIn("## NOW", mv["memory"])
        self.assertIn("PUBLIC_VERIFIED", mv["memory"])
        self.assertNotIn("SECRET_UNRESOLVED_HEADING", mv["memory"])
        self.assertNotIn("SECRET_UNCITED_LINE", mv["memory"])

        # F13b: Queued brief from brief_if_new carries source_gen + contributors; tightening contributor collar
        # before delivery invalidates stale text and reprojects cleanly under current redaction!
        secret_contrib = "SECRET_BRIEF_CONTRIB_F13B"
        self.hub.add_note({"from": "peer-1", "project": "alpha", "text": secret_contrib})
        self.hub.s.add_agent({
            "id": "alpha-janitor", "project": "alpha", "title": "Janitor", "provider": "claude",
            "account": "acct-1", "model": "claude-haiku-5-5", "mode": "managed",
            "cwd": self.tmp.name, "state": "idle", "last_activity": None,
        })
        nodes.set_seat(self.hub, "alpha", "janitor", {"agent": "alpha-janitor"})
        self.assertTrue(nodes.brief_if_new(self.hub, self.hub.s.agent("alpha-janitor")))
        bm = self.hub.s.messages(agent="alpha-janitor")[0]
        self.assertIn(secret_contrib, bm["body"])  # queued while peer-1 was OPEN
        self.assertTrue(bm.get("brief_meta"))

        # Now seal peer-1 BEFORE alpha-janitor receives its queued brief!
        collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT"})

        # Direct _row_inbound_ok MUST reject the stale brief; _redact_msg_for masks it; bare Runner without hub holds it!
        ok_raw, err_raw = self.hub.r._row_inbound_ok("alpha-janitor", bm)
        self.assertFalse(ok_raw)
        self.assertIn("stale", err_raw)
        self.assertEqual(self.hub._redact_msg_for(bm, None, viewer_verified=False)["body"], "[BLINDED]")

        # Full hub.r._claim_queued_batch reprojects the queued brief under current redaction (stripping secret_contrib!)
        claimed, _ = self.hub.r._claim_queued_batch("alpha-janitor", "t-f13b")
        self.assertEqual(len(claimed), 1)
        self.assertNotIn(secret_contrib, claimed[0]["body"])
        self.assertIn("[BLINDED]", claimed[0]["body"])

    def test_59_f14a_f14b_broadcast_body_and_derived_work_notes_redacted(self):
        # F14a: broadcast body redacted in broadcast_view, broadcasts, brief, and brief_text
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-f14v5"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-f14v5"})
        secret_body = "SECRET_BROADCAST_BODY_F14A"
        m_bc, _ = self.hub.s.enqueue("blind-1", secret_body, frm="owner")
        self.hub.s.x(
            "INSERT INTO broadcasts(id,idem,kind,body,from_agent,project,close,messages,created_at) "
            "VALUES('b-f14a','b-f14a','message',?,'owner','alpha',0,?,'2026-12-10T10:00:00Z')",
            (secret_body, json.dumps([{"agent": "blind-1", "message": m_bc["id"]}])),
        )
        row = self.hub.s.one("SELECT * FROM broadcasts WHERE id='b-f14a'")
        bv = fleet.broadcast_view(self.hub, row)
        self.assertEqual(bv["body"], "[BLINDED]")
        self.assertTrue(bv.get("redacted"))
        br = fleet.brief(self.hub, hours=720)
        self.assertNotIn(secret_body, json.dumps(br))
        self.assertNotIn(secret_body, br["text"])
        # Verified same-group peer CAN see the broadcast body
        bv_grp = fleet.broadcast_view(self.hub, row, viewer="blind-2", viewer_verified=True)
        self.assertEqual(bv_grp["body"], secret_body)

        # F14b: memory.close_work records source provenance; later sealing source agent redacts work.detail in brief & /api/work!
        secret_quote = "SECRET_DERIVED_WORK_QUOTE_F14B"
        w = fleet.work_add(self.hub, {"project": "alpha", "title": "Fix widget F14B", "from": "owner"})
        outline = {"sections": [{"h": "DONE", "points": [{"t": f"Fixed {secret_quote}", "m": [1], "q": secret_quote}]}]}
        old_call = memory._call
        memory._call = lambda *a, **kw: f"#{w['id']} done P1"
        self.addCleanup(setattr, memory, "_call", old_call)
        src_row = {"id": 4242, "project": "alpha", "agent": "peer-1", "provider": "claude",
                   "account": "acct-1", "created_at": "2026-12-10T10:00:00Z"}
        self.hub.s.x(
            "INSERT INTO memory_sessions(id,project,agent,provider,account,state,created_at) "
            "VALUES(4242,'alpha','peer-1','claude','acct-1','done','2026-12-10T10:00:00Z')"
        )
        closed_ids = memory.close_work(self.hub, src_row, outline, memory.settings(self.hub.s), {})
        self.assertEqual(closed_ids, [w["id"]])
        # Visible while peer-1 is OPEN
        self.assertIn(secret_quote, fleet.work_item(self.hub, w["id"])["detail"])

        # Seal peer-1 + blind-2 into group g-f14b -> owner & lead-1 MUST see [BLINDED] in brief & /api/work!
        collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT", "group": "g-f14b"})
        collar.set_collar(self.hub, "trig-1", {"mode": "AIRLOCK_1BIT", "group": "g-f14b"})
        br2 = fleet.brief(self.hub, hours=720)
        self.assertNotIn(secret_quote, json.dumps(br2))
        done_w = next(x for x in br2["work_done"] if x["id"] == w["id"])
        self.assertEqual(done_w["detail"], "[BLINDED]")
        st_w, w_http = self._req("GET", f"/api/work/{w['id']}")
        self.assertEqual(st_w, 200)
        self.assertEqual(w_http["detail"], "[BLINDED]")
        # Verified same-group peer trig-1 CAN see the derived detail
        self.assertIn(secret_quote, fleet.work_item(self.hub, w["id"], viewer="trig-1", viewer_verified=True)["detail"])

    def test_60_f15a_f15b_fail_closed_upload_provenance_and_shared_media_export_auth(self):
        from switchboard import ingine

        # F15a: Missing, malformed, or unverifiable upload sidecars MUST fail CLOSED (403)!
        os.makedirs(storemod.UPLOADS, exist_ok=True)
        uid_legacy = "u-legacy-nosidecar"
        with open(os.path.join(storemod.UPLOADS, uid_legacy + ".png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nLEGACY_BYTES")
        self.assertEqual(self._req("GET", f"/api/uploads/{uid_legacy}")[0], 403)
        self.assertEqual(self._req("GET", f"/api/uploads/{uid_legacy}", agent="lead-1")[0], 403)

        # Malformed sidecar JSON -> 403
        uid_bad = "u-bad-sidecar"
        with open(os.path.join(storemod.UPLOADS, uid_bad + ".png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nBAD_BYTES")
        with open(os.path.join(storemod.UPLOADS, uid_bad + ".meta.json"), "w") as f:
            f.write("{corrupt json")
        self.assertEqual(self._req("GET", f"/api/uploads/{uid_bad}")[0], 403)

        # Sidecar lacking valid agent attribution -> 403
        uid_noag = "u-noag-sidecar"
        with open(os.path.join(storemod.UPLOADS, uid_noag + ".png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nNOAG_BYTES")
        with open(os.path.join(storemod.UPLOADS, uid_noag + ".meta.json"), "w") as f:
            json.dump({"id": uid_noag, "agent_id": None}, f)
        self.assertEqual(self._req("GET", f"/api/uploads/{uid_noag}")[0], 403)

        # Explicit migration via adopt_legacy_upload restores verifiable attribution cleanly!
        storemod.adopt_legacy_upload(uid_legacy, agent_id="owner", project_id="alpha")
        st_mig, body_mig = self._req("GET", f"/api/uploads/{uid_legacy}")
        self.assertEqual(st_mig, 200)
        self.assertEqual(body_mig, b"\x89PNG\r\n\x1a\nLEGACY_BYTES")

        # F15b: POST /api/omni/upload records trusted uploader separately from requested scope,
        # and POST /api/media/<id>/save shares the exact same source-panel authorization boundary as GET /api/media/<id>!
        self.hub.s.add_agent({
            "id": "sb-dev-2", "project": "switchboard", "title": "SB Dev 2", "provider": "claude",
            "account": "acct-1", "mode": "terminal", "cwd": self.tmp.name, "state": "idle",
        })
        media_payload = b"\x89PNG\r\n\x1a\nSECRET_MEDIA_F15B"
        # Verified maintainer sb-dev uploads while OPEN requesting scope=omni (trying to hide behind omni!)
        st_up, up_meta = self._req(
            "POST", "/api/omni/upload?agent=omni&project=alpha",
            raw_bytes=media_payload, agent="sb-dev",
            extra_headers={"Content-Type": "image/png"},
        )
        self.assertEqual(st_up, 200)
        mid = up_meta["id"]
        self.assertEqual(up_meta["uploaded_by"], "sb-dev")
        self.assertEqual(up_meta["scope"], "omni")

        # Readable while sb-dev is OPEN
        st_pre, pre_bytes = self._req("GET", f"/api/media/{mid}")
        self.assertEqual(st_pre, 200)
        self.assertEqual(pre_bytes, media_payload)

        # Seal sb-dev + sb-dev-2 into group g-f15b
        collar.set_collar(self.hub, "sb-dev", {"mode": "AIRLOCK_1BIT", "group": "g-f15b"})
        collar.set_collar(self.hub, "sb-dev-2", {"mode": "AIRLOCK_1BIT", "group": "g-f15b"})

        # BOTH GET /api/media/<id> AND POST /api/media/<id>/save MUST return 403 for owner!
        export_dir = os.path.join(self.tmp.name, "export_proj")
        os.makedirs(export_dir, exist_ok=True)
        self.hub.s.x("UPDATE projects SET match=? WHERE id='alpha'", (json.dumps({"cwd": [export_dir]}),))
        st_get, _ = self._req("GET", f"/api/media/{mid}")
        self.assertEqual(st_get, 403)
        st_sav, _ = self._req("POST", f"/api/media/{mid}/save", {"project": "alpha", "filename": "leak.png"})
        self.assertEqual(st_sav, 403)
        self.assertFalse(os.path.exists(os.path.join(export_dir, "outputs", "omni", "leak.png")))

        # Direct ingine.save_media_to_project(..., hub=self.hub) also refuses redacted media!
        with self.assertRaises(PermissionError):
            ingine.save_media_to_project(mid, export_dir, "leak2.png", hub=self.hub, viewer=None, viewer_verified=False)

        # Verified same-group peer sb-dev-2 CAN read GET /api/media/<id>!
        st_grp, grp_bytes = self._req("GET", f"/api/media/{mid}", agent="sb-dev-2")
        self.assertEqual(st_grp, 200)
        self.assertEqual(grp_bytes, media_payload)

    def test_61_v6_shard1_auth_peer_ancestry_nested_identity_non_ascii_and_cred_forms(self):
        from unittest import mock

        # PUBLIC-ANCESTRY-PARITY: atlas-ingine recognized in AGENT_CLIS
        self.assertIn("atlas-ingine", barrier.AGENT_CLIS)

        # OWNER-TOKEN-INPUT: non-ASCII token returns False cleanly (no TypeError / HTTP 500)
        self.assertFalse(barrier.verify_owner_token("tökën-🚀", self.hub.owner_token))
        st_na, _ = self._raw_req("POST", "/api/auth", body={"token": "tökën-🚀"})[:2]
        self.assertEqual(st_na, 403)

        # OWNER-AUTH-CREDENTIAL-FORMS: POST /api/auth accepts JSON body, header alone, or cookie alone
        tok = self.hub.owner_token
        st_h, r_h, hdr_h = self._raw_req("POST", "/api/auth", body={}, headers={barrier.OWNER_TOKEN_HEADER: tok})
        self.assertEqual(st_h, 200)
        self.assertTrue(r_h["ok"])
        cookie_pair = (hdr_h.get("Set-Cookie") or "").split(";", 1)[0]
        self.assertIn(barrier.OWNER_COOKIE + "=", cookie_pair)
        st_c, r_c, _ = self._raw_req("POST", "/api/auth", body={}, headers={"Cookie": cookie_pair})
        self.assertEqual(st_c, 200)
        self.assertTrue(r_c["ok"])
        # Explicit wrong JSON token is rejected even when a valid cookie is also attached
        st_w, _, _ = self._raw_req("POST", "/api/auth", body={"token": "wrong"}, headers={"Cookie": cookie_pair})
        self.assertEqual(st_w, 403)

        # F03-AUTH-PEER: unresolved peer (NOBODY) and missing socket UID are refused 403 on POST /api/auth
        with mock.patch.object(barrier, "identify", return_value=barrier.NOBODY):
            st_unres, _, _ = self._raw_req("POST", "/api/auth", body={"token": tok})
            self.assertEqual(st_unres, 403)
        with mock.patch.object(barrier, "_socket_uid", return_value=None):
            st_nouid, _, _ = self._raw_req("POST", "/api/auth", body={"token": tok})
            self.assertEqual(st_nouid, 403)

        # F03-INCOMPLETE-ANCESTRY: failed mid-walk _proc() sets ancestry_complete=False -> owner_surface=False
        uid = os.getuid()
        partial_procs = {
            5002: {"pid": 5002, "ppid": 5001, "tty": 0, "comm": "python3", "start_time": 100, "uid": uid, "env": {}, "argv": ["python3"]},
            # pid 5001 missing -> walk stops before reaching PID 1 or hub_pid
        }
        with mock.patch.object(barrier, "_inode", return_value="999"), \
             mock.patch.object(barrier, "_socket_uid", return_value=uid), \
             mock.patch.object(barrier, "_holder", return_value=5002), \
             mock.patch.object(barrier, "_cgroup_is_agents", return_value=False), \
             mock.patch.object(barrier, "_proc", side_effect=lambda p: partial_procs.get(p)):
            c_inc = barrier.identify(40001, 8802, hub_pid=999999, owner_token_valid=True, hub_uid=uid)
            self.assertFalse(c_inc.ancestry_complete)
            self.assertFalse(c_inc.owner_surface)

        # F02-NESTED-IDENTITY: innermost registered agent wins over outer registered ancestor
        nested_procs = {
            6003: {"pid": 6003, "ppid": 6002, "tty": 0, "comm": "python3", "start_time": 300, "uid": uid, "env": {}, "argv": ["python3"]},
            6002: {"pid": 6002, "ppid": 6001, "tty": 0, "comm": "claude", "start_time": 200, "uid": uid, "env": {"SB_AGENT": "lead-1"}, "argv": ["claude"]},
            6001: {"pid": 6001, "ppid": 1, "tty": 0, "comm": "claude", "start_time": 100, "uid": uid, "env": {"SB_AGENT": "sb-dev"}, "argv": ["claude"]},
        }
        reg_pids = {6002: ("lead-1", 200), 6001: ("sb-dev", 100)}
        with mock.patch.object(barrier, "_inode", return_value="888"), \
             mock.patch.object(barrier, "_socket_uid", return_value=uid), \
             mock.patch.object(barrier, "_holder", return_value=6003), \
             mock.patch.object(barrier, "_cgroup_is_agents", return_value=False), \
             mock.patch.object(barrier, "_proc", side_effect=lambda p: nested_procs.get(p)):
            c_nest = barrier.identify(40002, 8802, hub_pid=999999, hub_agent_pids=reg_pids, hub_uid=uid)
            self.assertEqual(c_nest.agent, "lead-1")
            self.assertTrue(c_nest.verified)
            # Same for unverified SB_AGENT nesting when neither is registered
            c_env = barrier.identify(40002, 8802, hub_pid=999999, hub_agent_pids={}, hub_uid=uid)
            self.assertEqual(c_env.agent, "lead-1")
            self.assertFalse(c_env.verified)

    def test_62_v6_shard1_omni_sender_audit_redaction_focus_notifs_and_exhaustion(self):
        # F01-OMNI-SENDER: POST /api/omni/prompt from verified maintainer sb-dev preserves from_agent='sb-dev'
        st_om, res_om = self._req("POST", "/api/omni/prompt", {"text": "@lead-1 ping via omni"}, agent="sb-dev")
        self.assertEqual(st_om, 200)
        routed_mid = res_om.get("message_id")
        self.assertTrue(routed_mid)
        routed_m = self.hub.s.message(routed_mid)
        self.assertEqual(routed_m["from_agent"], "sb-dev")

        # F04-FOCUS: maintainer sb-dev refused 409 on POST /api/focus and GET /api/notifications
        st_f_m, _ = self._req("POST", "/api/focus", {"agent": "lead-1"}, agent="sb-dev")
        self.assertEqual(st_f_m, 409)
        st_n_m, _ = self._req("GET", "/api/notifications", agent="sb-dev")
        self.assertEqual(st_n_m, 409)
        # Authenticated owner still succeeds on both
        st_f_o, _ = self._req("POST", "/api/focus", {"agent": "lead-1"})
        self.assertEqual(st_f_o, 200)
        st_n_o, _ = self._req("GET", "/api/notifications")
        self.assertEqual(st_n_o, 200)

        # F04-AUDIT-REDACTION: denied mutation records normalized route template, NEVER caller-supplied path text
        collar.set_collar(self.hub, "sb-dev", {"mode": "AIRLOCK_1BIT"})
        canary = "EXFIL_PATH_CANARY_88421"
        st_den, _ = self._req("POST", f"/api/agents/{canary}/relaunch", {}, agent="sb-dev")
        self.assertEqual(st_den, 409)
        evs = self.hub.agent_events("sb-dev", viewer=None, viewer_verified=False)
        for ev in evs:
            self.assertNotIn(canary, ev.get("text") or "")

        # F07-EXHAUSTION-WRITE-RACE: Terminals.tick redacts exhaustion reason under _COLLAR_LOCK before writing DB
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        self.hub.s.enqueue("blind-1", "task under exhaustion", frm="owner")
        orig_ex = self.hub.agent_exhausted
        try:
            self.hub.agent_exhausted = lambda a, use=None: (
                {"kind": "out_of_context", "reason": "RAW_SCREEN_SECRET_9911"} if a["id"] == "blind-1" else None
            )
            self.hub.t.tick()
        finally:
            self.hub.agent_exhausted = orig_ex
        qrow = self.hub.s.one("SELECT error FROM messages WHERE to_agent='blind-1' AND state='queued' LIMIT 1")
        self.assertIsNotNone(qrow)
        self.assertNotIn("RAW_SCREEN_SECRET_9911", qrow["error"] or "")
        self.assertIn(collar.REDACTED_MARKER, qrow["error"] or "")

    def test_63_v6_shard1_owner_token_loopback_destination_gate_and_sb(self):
        from switchboard import gate
        self.assertTrue(gate._is_loopback_upstream("127.0.0.1:8802"))
        self.assertTrue(gate._is_loopback_upstream("localhost:8802"))
        self.assertTrue(gate._is_loopback_upstream("[::1]:8802"))
        self.assertFalse(gate._is_loopback_upstream("evil.example:8802"))
        self.assertFalse(gate._is_loopback_upstream("10.0.0.5:8802"))
        # Verify gate._upstream_headers omits owner token when UPSTREAM is non-loopback
        old_up = gate.UPSTREAM
        try:
            gate.UPSTREAM = "evil.example:8802"
            dummy = object.__new__(gate.Gate)
            dummy.headers = {"Host": "evil.example:8802"}
            hdrs = dummy._upstream_headers()
            self.assertNotIn(barrier.OWNER_TOKEN_HEADER, hdrs)
        finally:
            gate.UPSTREAM = old_up

    def test_64_v6_f08_f09a_f10b_post_claim_sterile_recheck_and_batch_snapshot(self):
        # 1. F08-F09a in Runner.start_turn: batch claimed while OPEN, tightened to TRIGGER_ONLY before spawn ->
        #    MUST NOT deliver earlier ordinary multi-msg render; requeues & marks sterile!
        self.hub.s.add_agent({
            "id": "m-f08", "project": "alpha", "title": "Managed F08", "provider": "claude",
            "account": "a1", "mode": "managed", "session_id": "sid-f08", "cwd": self.tmp.name, "state": "idle",
        })
        m1, _ = self.hub.s.enqueue("m-f08", "BIT:1", frm="lead-1")
        m2, _ = self.hub.s.enqueue("m-f08", "BIT:0", frm="lead-1")
        r = self.hub.r
        orig_claim = r._claim_queued_batch
        spawned = []
        orig_popen = runner.subprocess.Popen
        try:
            def claim_then_tighten(aid, turn, limit=10):
                msgs, ss = orig_claim(aid, turn, limit=limit)
                collar.set_collar(self.hub, "m-f08", {"mode": "TRIGGER_ONLY"})
                return msgs, ss
            r._claim_queued_batch = claim_then_tighten
            runner.subprocess.Popen = lambda argv, *a, **kw: (
                spawned.append(argv) if (argv and argv[0] == "claude") else orig_popen(argv, *a, **kw)
            )
            r.start_turn(self.hub.s.agent("m-f08"))
        finally:
            r._claim_queued_batch = orig_claim
            runner.subprocess.Popen = orig_popen
        self.assertEqual(spawned, [])
        self.assertEqual(self.hub.s.message(m1["id"])["state"], "queued")
        self.assertEqual(self.hub.s.message(m1["id"])["sterile"], 1)

        # 2. F08-F09a in OmniBus.poll_watches: sterile trigger delivered to mode='omni' omits '[from ... via sb]'
        self.hub.s.add_agent({
            "id": "omni-f08", "project": "alpha", "title": "Omni F08", "provider": "atlas-ingine",
            "account": "atlas-ingine", "mode": "omni", "session_id": "ing-f08", "cwd": self.tmp.name, "state": "idle",
        })
        collar.set_collar(self.hub, "omni-f08", {"mode": "TRIGGER_ONLY"})
        om, _ = self.hub.s.enqueue("omni-f08", "BIT:1", frm="lead-1")
        submitted = []
        cb_holder = []
        orig_sub = self.hub.omni.submit
        try:
            def cap_sub(b, **kw):
                submitted.append((b, kw))
                cb_holder.append(kw.get("on_complete"))
                return {"ok": True}
            self.hub.omni.submit = cap_sub
            self.hub.omni.poll_watches()
        finally:
            self.hub.omni.submit = orig_sub
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0][0]["text"], "BIT:1")
        self.assertNotIn("[from ", submitted[0][0]["text"])
        self.assertTrue(submitted[0][1].get("sterile"))
        # V6-S2-08: stays 'delivering' until worker invokes on_complete!
        self.assertEqual(self.hub.s.message(om["id"])["state"], "delivering")
        self.assertTrue(callable(cb_holder[0]))
        cb_holder[0](True, reply="ack")
        self.assertEqual(self.hub.s.message(om["id"])["state"], "done")
        self.hub.omni.active.pop("omni-f08", None)

        # 3. F10b in Terminals._confirm_one: original batch snapshot blocks late Enter if one row was requeued
        #    OR if recipient tightened to require sterile solo delivery!
        b1, _ = self.hub.s.enqueue("lead-1", "BIT:1", frm="peer-1")
        b2, _ = self.hub.s.enqueue("lead-1", "BIT:0", frm="peer-1")
        t_id = "pty-batch-f10b-snap"
        old_ts = "2020-01-01T00:00:00Z"
        for bm in (b1, b2):
            self.hub.s.x("UPDATE messages SET state='delivering', turn_id=?, delivered_at=? WHERE id=?", (t_id, old_ts, bm["id"]))
        self.hub.t._turn_batches = {t_id: {"ids": [b1["id"], b2["id"]], "sterile_solo": False}}
        # Requeue b2 so it loses turn_id while b1 still has turn_id -> late Enter MUST NOT press \r!
        self.hub.s.x("UPDATE messages SET state='queued', turn_id=NULL WHERE id=?", (b2["id"],))
        writes = []
        class FakeTerm:
            def view(self):
                return True, False, f"[sb batch {t_id[4:]}: 2 messages]"
            def write(self, s):
                writes.append(s)
            def dialog(self):
                return None
            def steady_for(self):
                return 10.0
        orig_term = self.hub.t.term
        try:
            self.hub.t.term = lambda aid: FakeTerm()
            self.hub.t._confirm_one(self.hub.s.message(b1["id"]))
        finally:
            self.hub.t.term = orig_term
        self.assertEqual(writes, [])

    def test_65_v6_f12a_v5_s2_02_v5_s2_10_memory_atomic_spawn_work_redaction_and_dedup(self):
        # F12a: _run_subprocess_checked aborts BEFORE Popen when check_fn raises under _COLLAR_LOCK
        spawned = []
        orig_popen = memory.subprocess.Popen
        try:
            memory.subprocess.Popen = lambda *a, **kw: spawned.append(a)
            def fail_chk():
                raise memory._CollarRedactedAbort()
            with self.assertRaises(memory._CollarRedactedAbort):
                memory._run_subprocess_checked(["true"], "secret", cwd=self.tmp.name, env={}, timeout=5, check_fn=fail_chk)
        finally:
            memory.subprocess.Popen = orig_popen
        self.assertEqual(spawned, [])

        # V5-S2-02: close_work and sweep_work mask redacted work.detail BEFORE sending prompt to writer
        secret_work = "WORK_DETAIL_SECRET_V5S202"
        w = fleet.work_add(self.hub, {"project": "alpha", "title": "Protected task", "detail": secret_work, "from": "blind-1"})
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        seen_prompts = []
        orig_call = memory._call
        try:
            def cap_call(hub, row, system, prompt, cfg, spent, **kw):
                seen_prompts.append(prompt)
                return ""
            memory._call = cap_call
            row = {"id": 99, "project": "alpha", "agent": "lead-1", "provider": "claude", "account": "a1", "created_at": "2026-12-10T00:00:00Z"}
            outline = {"sections": [{"h": "DONE", "points": [{"t": "finished thing", "m": [1]}]}]}
            memory.close_work(self.hub, row, outline, memory.settings(self.hub.s), {})
            self.hub.s.x(
                "INSERT OR REPLACE INTO memory(project,text,updated_at,sessions) VALUES('alpha',?,?,1)",
                ("NOW\n- finished [#99]", "2026-12-10T00:00:00Z"),
            )
            memory.sweep_work(self.hub, "alpha", "a1")
        finally:
            memory._call = orig_call
        self.assertGreaterEqual(len(seen_prompts), 1)
        for pr in seen_prompts:
            self.assertNotIn(secret_work, pr)

        # V5-S2-10: concurrent session_ended calls enqueue at most one pending row for same interval
        tr_path = os.path.join(self.tmp.name, "sess_dedup.jsonl")
        with open(tr_path, "w", encoding="utf-8") as f:
            f.write('{"type":"user","message":{"role":"user","content":"hello"}}\n')
            f.write('{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"world"}]}}\n')
        ag = self.hub.s.agent("lead-1")
        self.hub.s.set_setting("memory", {**memory.settings(self.hub.s), "enabled": True})
        orig_tp = discovery.transcript_path
        try:
            discovery.transcript_path = lambda prov, sid, acct=None: tr_path if sid == "sid-dedup-v6" else None
            results = []
            def call_end():
                results.append(memory.session_ended(self.hub, ag, "sid-dedup-v6", "test"))
            threads = [threading.Thread(target=call_end) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        finally:
            discovery.transcript_path = orig_tp
        non_none = [r for r in results if r is not None]
        self.assertEqual(len(non_none), 1)

    def test_66_v6_f13b_legacy_null_brief_meta_and_omni_v5_s2_01(self):
        # F13b: legacy queued brief with brief_meta=NULL fails closed when collar.generation > 0
        legacy_body = "You are the Lead Opus of project Alpha (alpha) in the owner's Switchboard.\n<project_wiki>\nLEGACY_SECRET\n</project_wiki>"
        ml, _ = self.hub.s.enqueue("lead-1", legacy_body, frm="owner", idem="node-brief:lead-1:1")
        self.assertIsNone(ml.get("brief_meta"))
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        self.assertTrue(nodes.brief_is_stale(self.hub, ml))
        ok_ref, _, err_ref = nodes.refresh_queued_brief(self.hub, ml)
        self.assertFalse(ok_ref)
        self.assertIn("legacy queued brief", err_ref)
        red_v = self.hub._redact_msg_for(ml, None, viewer_verified=False)
        self.assertEqual(red_v["body"], collar.REDACTED_MARKER)

        # F13b + V5-S2-01 in OmniBus.poll_watches: stale legacy brief held + cancelled row (rowcount==0) never submitted
        self.hub.s.add_agent({
            "id": "omni-f13", "project": "alpha", "title": "Omni F13", "provider": "atlas-ingine",
            "account": "atlas-ingine", "mode": "omni", "session_id": "ing-f13", "cwd": self.tmp.name, "state": "idle",
        })
        om_b, _ = self.hub.s.enqueue("omni-f13", legacy_body, frm="owner", idem="node-brief:omni-f13:1")
        submitted = []
        orig_sub = self.hub.omni.submit
        try:
            self.hub.omni.submit = lambda b, **kw: (submitted.append(b), {"ok": True})[1]
            self.hub.omni.poll_watches()
        finally:
            self.hub.omni.submit = orig_sub
        self.assertEqual(submitted, [])
        self.assertEqual(self.hub.s.message(om_b["id"])["state"], "held")

        # V5-S2-01: message cancelled before claim cannot be overwritten by poll_watches
        om_c, _ = self.hub.s.enqueue("omni-f13", "normal prompt", frm="owner")
        self.hub.s.x("UPDATE messages SET state='interrupted' WHERE id=?", (om_c["id"],))
        orig_sub = self.hub.omni.submit
        try:
            self.hub.omni.submit = lambda b, **kw: (submitted.append(b), {"ok": True})[1]
            self.hub.omni.poll_watches()
        finally:
            self.hub.omni.submit = orig_sub
        self.assertEqual(submitted, [])
        self.assertEqual(self.hub.s.message(om_c["id"])["state"], "interrupted")

    def test_67_v6_f14b_v5_s2_09_work_note_citation_and_atomic_update(self):
        # F14b: legacy hub-authored work item citing [n<id>] from blinded note author masks detail
        cur_n = self.hub.s.x(
            "INSERT INTO notes(project,agent,text,kind,created_at) VALUES('alpha','blind-1','secret note','note','2026-12-10T00:00:00Z')"
        )
        nid = cur_n.lastrowid
        cur_w = self.hub.s.x(
            "INSERT INTO work(project,title,detail,status,priority,created_by,created_at,updated_at,source_agents) "
            "VALUES('alpha','Legacy closed item',?,'done',2,'hub','2026-12-10T00:00:00Z','2026-12-10T00:00:00Z','[]')",
            (f"closed by the hub from project memory: SECRET_NOTE_SUMMARY [n{nid}]",),
        )
        wid = cur_w.lastrowid
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        item = fleet.work_item(self.hub, wid, viewer=None, viewer_verified=False)
        self.assertEqual(item["detail"], collar.REDACTED_MARKER)
        self.assertTrue(item.get("redacted"))

        # V5-S2-09: concurrent work_update preserves BOTH appended notes and BOTH source_agents
        w2 = fleet.work_add(self.hub, {"project": "alpha", "title": "Concurrent item"})
        def upd_worker(idx):
            fleet.work_update(self.hub, w2["id"], {
                "from": "owner", "note": f"note-from-{idx}", "source_agent": f"agent-{idx}",
            })
        t1 = threading.Thread(target=upd_worker, args=(1,))
        t2 = threading.Thread(target=upd_worker, args=(2,))
        t1.start(); t2.start(); t1.join(); t2.join()
        raw_w2 = self.hub.s.one("SELECT detail, source_agents FROM work WHERE id=?", (w2["id"],))
        self.assertIn("note-from-1", raw_w2["detail"])
        self.assertIn("note-from-2", raw_w2["detail"])
        srcs = set(json.loads(raw_w2["source_agents"]))
        self.assertEqual(srcs, {"agent-1", "agent-2"})

    def test_68_v6_f15a_f15b_v5_s2_03_uploads_media_mode0600_no_fabricate_and_prompt_auth(self):
        from switchboard import ingine
        # F15a: mode 0644 sidecar or missing id rejected; link_upload_message never fabricates missing sidecar
        up = save_upload(b"\x89PNG\r\n\x1a\nmodechk", "image/png", agent_id="owner", project_id="alpha")
        uid = up["id"]
        mp = storemod._upload_meta_path(uid)
        os.chmod(mp, 0o644)
        self.assertEqual(storemod.upload_meta_checked(uid)[1], "corrupt")
        self.assertEqual(self._req("GET", f"/api/uploads/{uid}")[0], 403)
        os.chmod(mp, 0o600)
        # Missing id field in sidecar -> corrupt -> 403
        with open(mp, "w", encoding="utf-8") as f:
            json.dump({"agent_id": "owner", "project_id": "alpha"}, f)
        self.assertEqual(storemod.upload_meta_checked(uid)[1], "corrupt")
        self.assertEqual(self._req("GET", f"/api/uploads/{uid}")[0], 403)
        # Unlink sidecar; link_upload_message MUST NOT recreate provenance from linking sender
        os.unlink(mp)
        storemod.link_upload_message(uid, "m-fake", from_agent="owner", to_agent="lead-1", project_id="alpha")
        self.assertFalse(os.path.exists(mp))
        self.assertEqual(self._req("GET", f"/api/uploads/{uid}")[0], 403)

        # F15b: direct save_media_to_project without hub fails closed; legacy media without uploaded_by fails closed under active collar
        med = ingine.save_media(b"\x89PNG\r\n\x1a\nleg", "image/png", project="alpha", agent="omni", uploaded_by=None)
        export_dir = os.path.join(self.tmp.name, "f15b_export")
        os.makedirs(export_dir, exist_ok=True)
        with self.assertRaises(PermissionError):
            ingine.save_media_to_project(med["id"], export_dir)
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        self.assertEqual(self._req("GET", f"/api/media/{med['id']}")[0], 403)
        with self.assertRaises(PermissionError):
            ingine.save_media_to_project(med["id"], export_dir, hub=self.hub)
        # Explicit owner adoption makes it readable again
        ingine.adopt_legacy_media(med["id"], uploaded_by="owner", project="alpha", actor="owner")
        self.assertEqual(self._req("GET", f"/api/media/{med['id']}")[0], 200)

        # V5-S2-03: Runner._authorized_attachments and OmniBus._attachment_metas skip uploads/media from redacted panel
        up_red = save_upload(b"\x89PNG\r\n\x1a\nredatt", "image/png", agent_id="blind-1", project_id="alpha")
        med_red = ingine.save_media(b"\x89PNG\r\n\x1a\nredmed", "image/png", project="alpha", agent="omni", uploaded_by="blind-1")
        fake_msg = {"id": "m-att", "attachments": json.dumps([up_red["id"]])}
        self.assertEqual(self.hub.r._authorized_attachments([fake_msg], "lead-1"), [])
        self.assertEqual(self.hub.omni._attachment_metas([up_red["id"], med_red["id"]], viewer="lead-1", viewer_verified=True), [])

    def test_69_v6_v5_s2_04_v5_s2_05_team_redaction_and_atomic_collar_gen_tx(self):
        # V5-S2-04: /api/projects/alpha/team redacts blinded panel messages, replies, notes, work, decisions, legacy briefs
        sec_msg = "TEAM_SECRET_MSG_901"
        sec_note = "TEAM_SECRET_NOTE_902"
        sec_dec = "TEAM_SECRET_DEC_903"
        m, _ = self.hub.s.enqueue("blind-1", sec_msg, frm="owner")
        self.hub.s.x("UPDATE messages SET reply=? WHERE id=?", ("TEAM_SECRET_REPLY_904", m["id"]))
        self.hub.s.x("INSERT INTO notes(project,agent,text,kind,created_at) VALUES('alpha','blind-1',?,'note',?)",
                     (sec_note, storemod.now()))
        self.hub.s.x("INSERT INTO decisions(id,project,agent,question,answer,options,state,created_at) VALUES('d-t1','alpha','blind-1',?,?,'[]','answered',?)",
                     (sec_dec, "TEAM_SECRET_ANS_905", storemod.now()))
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        st, tv = self._req("GET", "/api/projects/alpha/team?hours=24")
        self.assertEqual(st, 200)
        blob = json.dumps(tv)
        for s in (sec_msg, sec_note, sec_dec, "TEAM_SECRET_REPLY_904", "TEAM_SECRET_ANS_905"):
            self.assertNotIn(s, blob)
        self.assertTrue(any(ev.get("redacted") for ev in tv["events"]))

        # V5-S2-05: collar update + generation increment happen in one atomic store.tx() (rollback on mid-tx error)
        gen_before = collar.generation(self.hub)
        mode_before = collar.get_collar(self.hub, "peer-1")["mode"]
        orig_bump = collar._bump_generation
        try:
            def boom_bump(store):
                raise RuntimeError("simulated crash before gen bump")
            collar._bump_generation = boom_bump
            with self.assertRaises(RuntimeError):
                collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT"})
        finally:
            collar._bump_generation = orig_bump
        self.assertEqual(collar.generation(self.hub), gen_before)
        self.assertEqual(collar.get_collar(self.hub, "peer-1")["mode"], mode_before)

    def test_70_v6_v5_s2_06_v5_s2_07_v5_s2_08_nonblocking_io_pid_start_and_interrupted_abort(self):
        # V5-S2-06: Runner.start_turn and Runner.inject MUST NOT hold _COLLAR_LOCK during pipe.write()!
        self.hub.s.add_agent({
            "id": "m-v6", "project": "alpha", "title": "Managed V6", "provider": "claude",
            "account": "a1", "mode": "managed", "session_id": "sid-v6", "cwd": self.tmp.name, "state": "idle",
        })
        lock_free_in_write = []
        def check_lock_free_from_other_thread():
            res = []
            def probe():
                got = collar._COLLAR_LOCK.acquire(blocking=False)
                if got:
                    collar._COLLAR_LOCK.release()
                res.append(got)
            t = threading.Thread(target=probe)
            t.start(); t.join()
            lock_free_in_write.append(res[0])

        class SpyPipe:
            closed = False
            def write(self, data):
                check_lock_free_from_other_thread()
                return len(data)
            def flush(self):
                pass
            def close(self):
                self.closed = True

        class SpyProc:
            pid = os.getpid()
            def __init__(self):
                self.stdin = SpyPipe()

        self.hub.s.enqueue("m-v6", "first msg", frm="owner")
        orig_popen = runner.subprocess.Popen
        try:
            runner.subprocess.Popen = lambda argv, *a, **kw: (
                SpyProc() if (argv and argv[0] == "claude") else orig_popen(argv, *a, **kw)
            )
            self.hub.r.start_turn(self.hub.s.agent("m-v6"))
            m_inj, _ = self.hub.s.enqueue("m-v6", "injected msg", frm="owner", mode="inject")
            self.assertTrue(self.hub.r.inject(m_inj))
        finally:
            runner.subprocess.Popen = orig_popen
        self.assertEqual(lock_free_in_write, [True, True])

        # V5-S2-07: Runner.interrupt refuses os.killpg when pid_start mismatches live /proc/<pid>/stat
        killed = []
        orig_killpg = runner.os.killpg
        try:
            runner.os.killpg = lambda p, sig: killed.append((p, sig))
            self.hub.s.x("UPDATE messages SET pid=?, pid_start=? WHERE to_agent='m-v6' AND state='delivering'",
                         (os.getpid(), 1))  # guaranteed wrong start_time
            self.hub.r.interrupt("m-v6")
        finally:
            runner.os.killpg = orig_killpg
        self.assertEqual(killed, [])

        # V5-S2-08: Runner.start_turn reloads delivery state and aborts without Popen if interrupted before spawn
        self.hub.s.enqueue("m-v6", "interrupted before spawn", frm="owner")
        spawned_v8 = []
        orig_claim = self.hub.r._claim_queued_batch
        orig_popen = runner.subprocess.Popen
        try:
            def claim_then_interrupt(aid, turn, limit=10):
                msgs, ss = orig_claim(aid, turn, limit=limit)
                self.hub.s.x("UPDATE messages SET state='interrupted' WHERE turn_id=?", (turn,))
                return msgs, ss
            self.hub.r._claim_queued_batch = claim_then_interrupt
            runner.subprocess.Popen = lambda argv, *a, **kw: (
                spawned_v8.append(argv) if (argv and argv[0] == "claude") else orig_popen(argv, *a, **kw)
            )
            self.hub.r.start_turn(self.hub.s.agent("m-v6"))
        finally:
            self.hub.r._claim_queued_batch = orig_claim
            runner.subprocess.Popen = orig_popen
        self.assertEqual(spawned_v8, [])

    def test_71_v7_gate_cookie_auth_block_ipv6_ws_loopback_and_proxy_bypass(self):
        from switchboard import gate
        import http.client as _hc
        import importlib.machinery, importlib.util, urllib.request as _ur

        # OWNER-GATE-IPV6-WS + OWNER-TOKEN-DESTINATION: bracketed IPv6 parsed unbracketed, wider 127.x rejected
        self.assertEqual(gate._parse_upstream("[::1]:8802"), ("::1", 8802))
        self.assertEqual(gate._parse_upstream("127.0.0.1:8802"), ("127.0.0.1", 8802))
        self.assertTrue(gate._is_loopback_upstream("[::1]:8802"))
        self.assertTrue(gate._is_loopback_upstream("localhost:8802"))
        self.assertFalse(gate._is_loopback_upstream("127.0.0.2:8802"))
        self.assertFalse(gate._is_loopback_upstream("10.0.0.1:8802"))
        self.assertTrue(gate._is_owner_set_cookie(f"{barrier.OWNER_COOKIE}=abc; HttpOnly; SameSite=Strict"))
        self.assertFalse(gate._is_owner_set_cookie("other_cookie=abc"))

        # OWNER-GATE-COOKIE-DISCLOSURE: phone gate refuses /api/auth (403) and strips sb_owner Set-Cookie on _proxy()
        class FakeResp:
            status = 200
            def read(self):
                return b'{"ok":true}'
            def getheaders(self):
                return [
                    ("Content-Type", "application/json"),
                    ("Set-Cookie", f"{barrier.OWNER_COOKIE}=SECRET_OWNER_TOK; Path=/; HttpOnly; SameSite=Strict"),
                    ("Set-Cookie", "ui_pref=dark; Path=/"),
                ]

        class FakeConn:
            def __init__(self, host, port, timeout=None):
                self.host, self.port = host, port
            def request(self, *a, **kw):
                pass
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass

        sent_headers = []
        sent_status = []
        g = gate.Gate.__new__(gate.Gate)
        g.command = "POST"
        g.path = "/api/auth"
        g.headers = _hc.HTTPMessage()
        g._body_read = True
        g.close_connection = False
        g.connection = type("C", (), {"settimeout": lambda self, t: None})()
        g.wfile = type("W", (), {"write": lambda self, b: None})()
        g.send_response = lambda code: sent_status.append(code)
        g.send_header = lambda k, v: sent_headers.append((k, v))
        g.end_headers = lambda: None
        g._route()
        self.assertEqual(sent_status[-1], 403)

        # Now test _proxy strips sb_owner Set-Cookie while keeping benign cookies
        sent_headers.clear()
        sent_status.clear()
        g.command = "GET"
        g.path = "/api/overview"
        orig_conn = gate.http.client.HTTPConnection
        try:
            gate.http.client.HTTPConnection = FakeConn
            g._proxy()
        finally:
            gate.http.client.HTTPConnection = orig_conn
        self.assertEqual(sent_status[-1], 200)
        sc_vals = [v for k, v in sent_headers if k.lower() == "set-cookie"]
        self.assertFalse(any(barrier.OWNER_COOKIE in v for v in sc_vals))
        self.assertTrue(any("ui_pref=dark" in v for v in sc_vals))

        # OWNER-TOKEN-DESTINATION: bin/sb opener ignores HTTP_PROXY/ALL_PROXY via ProxyHandler({})
        sb_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "sb")
        prev_proxy = os.environ.get("HTTP_PROXY")
        os.environ["HTTP_PROXY"] = "http://evil-proxy.invalid:9999"
        try:
            loader = importlib.machinery.SourceFileLoader("sb_cli_v7_test", sb_path)
            spec = importlib.util.spec_from_loader(loader.name, loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
        finally:
            if prev_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = prev_proxy
        ph = [h for h in mod._SB_OPENER.handlers if isinstance(h, _ur.ProxyHandler)]
        self.assertEqual(ph, [])

    def test_72_v7_barrier_peer_binding_surrogate_auth_peer_and_cred_forms(self):
        from unittest import mock
        tok = self.hub.owner_token
        uid = os.getuid()

        # OWNER-TOKEN-INPUT: unpaired UTF-16 surrogate returns False cleanly and HTTP 403 (never 500)
        self.assertFalse(barrier.verify_owner_token("\ud800", tok))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/api/auth", body=b'{"token":"\\ud800"}', headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 403)
        finally:
            conn.close()

        # F03-AUTH-PEER: literal None caller AND unmanaged caller both return 403 (never 409 or 500)
        with mock.patch.object(barrier, "identify", return_value=None):
            self.assertEqual(self._raw_req("POST", "/api/auth", body={"token": tok})[0], 403)
        with mock.patch.object(barrier, "identify", return_value=barrier.Caller(4242, None, True, False, False, True)):
            self.assertEqual(self._raw_req("POST", "/api/auth", body={"token": tok})[0], 403)

        # OWNER-AUTH-CREDENTIAL-FORMS: valid sb_owner cookie + stale X-Switchboard-Owner-Token returns 200
        st_ex, _, hdr_ex = self._raw_req("POST", "/api/auth", body={"token": tok})
        self.assertEqual(st_ex, 200)
        cookie_pair = (hdr_ex.get("Set-Cookie") or "").split(";", 1)[0]
        st_mix, r_mix, _ = self._raw_req(
            "POST", "/api/auth", body={},
            headers={"Cookie": cookie_pair, barrier.OWNER_TOKEN_HEADER: "stale-old-token"},
        )
        self.assertEqual(st_mix, 200)
        self.assertTrue(r_mix["ok"])

        # F03-PEER-BINDING: missing sock_uid NEVER falls back to /proc uid; CLI ancestor on another port rejected
        clean_procs = {
            7001: {"pid": 7001, "ppid": 1, "tty": 0, "comm": "python3", "start_time": 100, "uid": uid, "env": {}, "argv": ["python3"]},
        }
        with mock.patch.object(barrier, "_inode", return_value="777"), \
             mock.patch.object(barrier, "_socket_uid", return_value=None), \
             mock.patch.object(barrier, "_holder", return_value=7001), \
             mock.patch.object(barrier, "_cgroup_is_agents", return_value=False), \
             mock.patch.object(barrier, "_proc", side_effect=lambda p: clean_procs.get(p)):
            c_no_sock_uid = barrier.identify(40100, 8802, hub_pid=999999, owner_token_valid=True, hub_uid=uid)
            self.assertFalse(c_no_sock_uid.owner_surface)

        cross_port_cli = {
            7010: {"pid": 7010, "ppid": 1, "tty": 0, "comm": "claude", "start_time": 50, "uid": uid,
                   "env": {"SB_HUB": "http://127.0.0.1:9999"}, "argv": ["claude"]},
            7011: {"pid": 7011, "ppid": 7010, "tty": 0, "comm": "python3", "start_time": 60, "uid": uid,
                   "env": {}, "argv": ["python3"]},
        }
        with mock.patch.object(barrier, "_inode", return_value="778"), \
             mock.patch.object(barrier, "_socket_uid", return_value=uid), \
             mock.patch.object(barrier, "_holder", return_value=7011), \
             mock.patch.object(barrier, "_cgroup_is_agents", return_value=False), \
             mock.patch.object(barrier, "_proc", side_effect=lambda p: cross_port_cli.get(p)):
            c_xcli = barrier.identify(40101, 8802, hub_pid=999999, owner_token_valid=True, hub_uid=uid)
            self.assertTrue(c_xcli.unmanaged)
            self.assertFalse(c_xcli.owner_surface)

        # F03-INCOMPLETE-ANCESTRY: stopping at hub_pid when hub_start_time is unavailable MUST fail closed
        child_of_hub = {
            7020: {"pid": 7020, "ppid": 999999, "tty": 0, "comm": "python3", "start_time": 70, "uid": uid, "env": {}, "argv": ["python3"]},
        }
        with mock.patch.object(barrier, "_inode", return_value="779"), \
             mock.patch.object(barrier, "_socket_uid", return_value=uid), \
             mock.patch.object(barrier, "_holder", return_value=7020), \
             mock.patch.object(barrier, "_proc_start_time", return_value=None), \
             mock.patch.object(barrier, "_cgroup_is_agents", return_value=False), \
             mock.patch.object(barrier, "_proc", side_effect=lambda p: child_of_hub.get(p)):
            c_no_hst = barrier.identify(40102, 8802, hub_pid=999999, owner_token_valid=True, hub_uid=uid)
            self.assertFalse(c_no_hst.ancestry_complete)
            self.assertFalse(c_no_hst.owner_surface)

    def test_73_v7_audit_allowlist_notifications_overview_decisions_project_patch_and_ws_lockfree(self):
        # F04-AUDIT-REDACTION: identifier position NEVER echoes vocabulary words; historical arbitrary uppercase scrubbed
        self.assertEqual(hubmod.Hub._audit_endpoint("/api/agents/projects"), "/api/agents/<id>")
        self.assertEqual(hubmod.Hub._audit_endpoint("/api/agents/secret-word/start"), "/api/agents/<id>/start")
        self.assertEqual(hubmod.Hub._audit_endpoint("/api/unknown-route/projects"), "/api/<other>")
        self.hub.s.event("blind-1", "collar_egress_blocked", json.dumps({
            "byte_len": 10, "endpoint": "LEAKED_SECRET_WORD", "from": "blind-1", "mode": "AIRLOCK_1BIT", "to": "lead-1",
        }))
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT"})
        evs = self.hub.agent_events("blind-1")
        leaked_hits = [e for e in evs if "LEAKED_SECRET_WORD" in (e.get("text") or "")]
        self.assertEqual(leaked_hits, [])
        self.assertTrue(any('"<redacted>"' in (e.get("text") or "") for e in evs if e.get("kind") == "collar_egress_blocked"))

        # F07-NOTIFICATION-REDACTION: panel blinded AFTER notification creation has text scrubbed on GET /api/notifications
        self.hub.notify("lead-1", "RAW_CTX_EXHAUSTION_CANARY_V7", kind="context", idem="v7-ctx-lead1")
        collar.set_collar(self.hub, "lead-1", {"mode": "BLIND_UI"})
        st_n, notifs = self._req("GET", "/api/notifications")
        self.assertEqual(st_n, 200)
        self.assertNotIn("RAW_CTX_EXHAUSTION_CANARY_V7", json.dumps(notifs))
        matched = [n for n in notifs["items"] if n.get("agent") == "lead-1"]
        self.assertTrue(matched and matched[0]["text"] == collar.REDACTED_MARKER)

        # V6-S2-04: GET /api/overview redacts decisions from blinded author (question + options)
        did = storemod.new_id("d")
        self.hub.s.x(
            "INSERT INTO decisions(id,project,agent,question,options,created_at) VALUES(?,?,?,?,?,?)",
            (did, "alpha", "lead-1", "SECRET_DECISION_Q_V7", json.dumps(["SECRET_OPT_A", "SECRET_OPT_B"]), storemod.now()),
        )
        st_ov, ov = self._req("GET", "/api/overview")
        self.assertEqual(st_ov, 200)
        self.assertNotIn("SECRET_DECISION_Q_V7", json.dumps(ov))
        self.assertNotIn("SECRET_OPT_A", json.dumps(ov))
        d_ov = next(d for d in ov["decisions"] if d["id"] == did)
        self.assertEqual(d_ov["question"], collar.REDACTED_MARKER)
        self.assertEqual(d_ov["options"], [])
        collar.set_collar(self.hub, "lead-1", {"mode": "OPEN"})

        # F04-PROJECT-WRITE-RACE: PATCH /api/projects/alpha holds _COLLAR_LOCK through upsert_project
        lock_held_in_upsert = []
        orig_upsert = self.hub.s.upsert_project
        def spy_upsert(doc):
            got = []
            def probe():
                acq = collar._COLLAR_LOCK.acquire(blocking=False)
                if acq:
                    collar._COLLAR_LOCK.release()
                got.append(not acq)
            t = threading.Thread(target=probe)
            t.start(); t.join()
            lock_held_in_upsert.append(got[0])
            return orig_upsert(doc)
        try:
            self.hub.s.upsert_project = spy_upsert
            st_p, _ = self._req("PATCH", "/api/projects/alpha", {"status_note": "v7-atomic"})
            self.assertEqual(st_p, 200)
        finally:
            self.hub.s.upsert_project = orig_upsert
        self.assertEqual(lock_held_in_upsert, [True])

        # V5-S2-06 (WS): Hub.terminal_session MUST release _COLLAR_LOCK BEFORE calling sock.send()
        ws_lock_free = []
        class SpySock:
            closed = False
            sending_since = 0.0
            def send(self, payload):
                res = []
                def probe():
                    acq = collar._COLLAR_LOCK.acquire(blocking=False)
                    if acq:
                        collar._COLLAR_LOCK.release()
                    res.append(acq)
                t = threading.Thread(target=probe)
                t.start(); t.join()
                ws_lock_free.append(res[0])
            def recv(self):
                raise ConnectionError("done")
            def close(self):
                self.closed = True
            def abort(self):
                self.closed = True
        orig_sb = self.hub.t.scrollback
        try:
            self.hub.t.scrollback = lambda aid: b"hello terminal replay"
            self.hub.terminal_session(SpySock(), self.hub.s.agent("lead-1"), start=False)
        finally:
            self.hub.t.scrollback = orig_sb
        self.assertTrue(ws_lock_free and all(ws_lock_free))

    def test_74_v7_omni_redaction_sterile_direct_lock_reservation_and_runner_skip(self):
        from switchboard import ingine
        # Create native Omni agent
        self.hub.s.add_agent({
            "id": "omni-v7", "project": "alpha", "title": "Omni V7", "provider": "atlas-ingine",
            "account": "atlas-ingine", "mode": "omni", "session_id": "ing-v7", "cwd": self.tmp.name, "state": "idle",
        })
        # V6-S2-07: Runner.tick() skips mode='omni' agents (does NOT hold queued messages for missing tmux pane)
        m_skip, _ = self.hub.s.enqueue("omni-v7", "hello native omni", frm="owner")
        self.hub.r.tick()
        self.assertEqual(self.hub.s.message(m_skip["id"])["state"], "queued")
        self.hub.s.x("DELETE FROM messages WHERE id=?", (m_skip["id"],))

        # V6-S2-10: direct submit() to a logic_only_lock native Omni panel is refused!
        collar.set_collar(self.hub, "omni-v7", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True})
        with self.assertRaises(PermissionError):
            self.hub.omni.submit({"agent": "omni-v7", "text": "direct locked prompt"}, actor="owner")
        collar.release_lock(self.hub, "omni-v7", exit_kind="CIRCUIT_POP", reason="v7 test")

        # F08-F09a: sterile=True in OmniBus.submit bypasses ordinary builder (zero launch note/ledger/history)
        collar.set_collar(self.hub, "omni-v7", {"mode": "TRIGGER_ONLY"})
        seen_msgs = []
        done_ev = threading.Event()
        orig_health = ingine.health
        orig_stream = ingine.stream_chat
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            def fake_stream(url, scope, msgs, **kw):
                seen_msgs.append(msgs)
                if kw.get("on_delta"):
                    kw["on_delta"]("SECRET_OMNI_DELTA_V7")
                return {"text": "SECRET_OMNI_REPLY_V7", "reasoning": "SECRET_REASON_V7",
                        "model": "m1", "usage": {}, "items": [], "elapsed_s": 0.1, "cancelled": False}
            ingine.stream_chat = fake_stream
            q_sse = self.hub.omni.subscribe("omni-v7")
            try:
                res = self.hub.omni.submit(
                    {"agent": "omni-v7", "text": "BIT:1"},
                    actor="lead-1", viewer_verified=True, sterile=True,
                    on_complete=lambda ok, **kw: done_ev.set(),
                )
                self.assertTrue(res["ok"])
                self.assertTrue(done_ev.wait(timeout=5.0))
                # F08-F09a: strictly the sterile trigger message, zero system/ledger/history messages!
                self.assertEqual(seen_msgs, [[{"role": "user", "content": "BIT:1"}]])
                # V6-S2-01 + F04-OMNI-REPLY-REDACTION: blinded/collared panel suppresses SSE delta & masks item/state!
                sse_evs = []
                while not q_sse.empty():
                    sse_evs.append(q_sse.get_nowait())
                self.assertFalse(any(e["event"] == "delta" for e in sse_evs))
                self.assertNotIn("SECRET_OMNI_REPLY_V7", json.dumps(sse_evs))
                st_omni = self.hub.omni.state("omni-v7", viewer=None, viewer_verified=False)
                self.assertNotIn("SECRET_OMNI_REPLY_V7", json.dumps(st_omni["entries"]))
                self.assertNotIn("SECRET_REASON_V7", json.dumps(st_omni["entries"]))
            finally:
                self.hub.omni.unsubscribe("omni-v7", q_sse)
        finally:
            ingine.health = orig_health
            ingine.stream_chat = orig_stream

        # F04-OMNI-REPLY-REDACTION: watched Switchboard panel that becomes BLIND_UI does NOT leak reply onto global canvas!
        collar.set_collar(self.hub, "lead-1", {"mode": "BLIND_UI"})
        mw, _ = self.hub.s.enqueue("lead-1", "routed task", frm="owner")
        self.hub.s.x("UPDATE messages SET state='done', reply='BLIND_WATCH_SECRET_V7', finished_at=? WHERE id=?",
                     (storemod.now(), mw["id"]))
        sid_g = self.hub.omni.state("omni")["session_id"]
        self.hub.omni.watches[mw["id"]] = {
            "scope": "omni", "sid": sid_g, "agent": "lead-1", "item_id": "it-watch-v7",
            "channel": "text", "label": "watch test", "started_at": time.time(),
            "last_stream_text": "", "last_state": "delivered", "baseline_text": "",
        }
        qg = self.hub.omni.subscribe("omni")
        try:
            self.hub.omni.poll_watches()
            gevs = []
            while not qg.empty():
                gevs.append(qg.get_nowait())
            self.assertNotIn("BLIND_WATCH_SECRET_V7", json.dumps(gevs))
            self.assertNotIn("BLIND_WATCH_SECRET_V7", json.dumps(self.hub.omni.state("omni")["entries"]))
        finally:
            self.hub.omni.unsubscribe("omni", qg)
        collar.set_collar(self.hub, "lead-1", {"mode": "OPEN"})

        # V5-S2-03 (Omni): _route_to_switchboard_agent strips media unauthorized for target before [Attached files: ...]
        meta_beta = ingine.save_media(b"\x89PNG\r\n\x1a\nbeta", "image/png", project="beta", agent="beta-lead",
                                      name="beta.png", uploaded_by="beta-lead", scope="beta-lead")
        res_rt = self.hub.omni._route_to_switchboard_agent(
            "omni", sid_g, "lead-1", "check this", "text",
            [{"id": meta_beta["id"], "path": meta_beta["path"], "media_type": "image/png"}],
            "check this", sender="owner",
        )
        m_rt = self.hub.s.message(res_rt["message_id"])
        self.assertNotIn(meta_beta["path"], m_rt["body"])
        self.hub.omni.watches.pop(res_rt["message_id"], None)

    def test_75_v7_uploads_0600_media_symlink_unlimited_legacy_send_link_and_brief_meta(self):
        from switchboard import ingine
        # F15a & F15b: exact 0600 mode required on opened fd (0700 MUST be rejected as corrupt!)
        up = save_upload(b"\x89PNG\r\n\x1a\nexact600", "image/png", agent_id="owner", project_id="alpha")
        mp = storemod._upload_meta_path(up["id"])
        os.chmod(mp, 0o700)
        self.assertEqual(storemod.upload_meta_checked(up["id"])[1], "corrupt")
        os.chmod(mp, 0o600)
        self.assertEqual(storemod.upload_meta_checked(up["id"])[1], "ok")

        med = ingine.save_media(b"\x89PNG\r\n\x1a\nmed600", "image/png", project="alpha", agent="lead-1",
                                name="m600.png", uploaded_by="lead-1", scope="lead-1")
        idx_p = os.path.join(ingine.media_root(), ".index", med["id"] + ".json")
        os.chmod(idx_p, 0o700)
        self.assertEqual(ingine.media_meta_checked(med["id"])[1], "corrupt")
        os.chmod(idx_p, 0o600)
        self.assertEqual(ingine.media_meta_checked(med["id"])[1], "ok")

        # F15b: symlinked outputs/ directory inside project refuses save_media_to_project
        proj_sym = os.path.join(self.tmp.name, "proj_media_sym")
        out_escape = os.path.join(self.tmp.name, "out_media_escape")
        os.makedirs(proj_sym, exist_ok=True)
        os.makedirs(out_escape, exist_ok=True)
        os.symlink(out_escape, os.path.join(proj_sym, "outputs"))
        with self.assertRaises(PermissionError):
            ingine.save_media_to_project(med["id"], proj_sym, "esc.png", hub=self.hub)
        self.assertEqual(os.listdir(out_escape), [])

        # F15b: legacy media lacking uploaded_by MUST NOT treat verified unlimited agent sb-dev as human owner!
        leg = ingine.save_media(b"\x89PNG\r\n\x1a\nleg", "image/png", project="alpha", agent="omni",
                                name="leg.png", uploaded_by=None, scope="omni")
        # Even with zero active collars, verified sb-dev is refused 403 while human owner still passes
        self.assertFalse(collar.has_any_active(self.hub))
        st_sb, _ = self._req("GET", f"/api/media/{leg['id']}", agent="sb-dev")
        self.assertEqual(st_sb, 403)
        st_own, _ = self._req("GET", f"/api/media/{leg['id']}")
        self.assertEqual(st_own, 200)

        # V6-S2-03: Hub.send() refuses attaching another project's upload BEFORE linking it
        up_beta = save_upload(b"\x89PNG\r\n\x1a\nbetasecret", "image/png", agent_id="beta-lead", project_id="beta")
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "peer-1", "from": "lead-1", "body": "steal", "attachments": [up_beta["id"]]})
        self.assertEqual(storemod.upload_meta(up_beta["id"]).get("links"), [])

        # V6-S2-02: POST /api/agents strips caller brief_meta AND refresh_queued_brief binds from destination row
        from unittest import mock as _mock
        with _mock.patch.object(discovery, "accounts", return_value=[{"name": "a1", "kind": "claude", "email": ""}]):
            st_mk, ag_mk = self._req("POST", "/api/agents", {
                "provider": "claude", "account": "a1", "cwd": self.tmp.name, "project": "alpha",
                "title": "Spoofed Brief Agent", "prompt": "hello",
                "brief_meta": {"project": "beta", "role": "lead", "viewer": "owner", "viewer_verified": False, "source_gen": 0},
            }, agent="lead-1")
        self.assertEqual(st_mk, 200)
        m_mk = self.hub.s.one("SELECT * FROM messages WHERE to_agent=? ORDER BY created_at DESC LIMIT 1", (ag_mk["id"],))
        self.assertIsNone(m_mk.get("brief_meta"))
        # Directly inject poisoned brief_meta pointing to beta + viewer=None -> refresh_queued_brief binds alpha + dest!
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        self.hub.s.x(
            "UPDATE messages SET brief_meta=? WHERE id=?",
            (json.dumps({"project": "beta", "role": "lead", "viewer": None, "viewer_verified": False, "source_gen": 0, "contributors": []}), m_mk["id"]),
        )
        ok_r, refreshed, _err = nodes.refresh_queued_brief(self.hub, self.hub.s.message(m_mk["id"]))
        self.assertTrue(ok_r)
        rmeta = json.loads(refreshed["brief_meta"])
        self.assertEqual(rmeta["project"], "alpha")
        self.assertEqual(rmeta["viewer"], ag_mk["id"])
        self.assertTrue(rmeta["viewer_verified"])

    def test_76_v7_terminals_batch_confirm_cas_runner_kill_null_fleet_retention_memory_collar(self):
        from switchboard import retention, team, terminals as tmod
        # F10b: durable batch snapshot persists in SQLite & survives single-row timeout; missing batch snapshot fails closed
        b1, _ = self.hub.s.enqueue("lead-1", "batch one", frm="peer-1")
        b2, _ = self.hub.s.enqueue("lead-1", "batch two", frm="peer-1")
        tid = "pty-batch-v7-dur"
        old_ts = "2020-01-01T00:00:00Z"
        for bm in (b1, b2):
            self.hub.s.x("UPDATE messages SET state='delivering', turn_id=?, delivered_at=? WHERE id=?", (tid, old_ts, bm["id"]))
        self.hub.t._save_turn_batch(tid, [b1["id"], b2["id"]], False)
        # Clear in-memory cache to simulate restart/reattach -> still loads from SQLite!
        self.hub.t._turn_batches.clear()
        self.assertEqual(self.hub.t._get_turn_batch(tid)["ids"], [b1["id"], b2["id"]])
        # Timeout b1 -> snapshot stays until ALL rows leave 'delivering', and b2 retry is refused because b1 failed!
        self.hub.t.retried_enter[tid] = time.time() - 30
        self.hub.t._confirm_one(self.hub.s.message(b1["id"]))
        self.assertEqual(self.hub.s.message(b1["id"])["state"], "failed")
        self.assertIsNotNone(self.hub.t._get_turn_batch(tid))
        self.assertFalse(self.hub.t._batch_retry_allowed("lead-1", tid, b2["id"]))
        # Missing snapshot on a batch turn fails CLOSED
        self.assertFalse(self.hub.t._batch_retry_allowed("lead-1", "pty-batch-nosnap", b2["id"]))

        # V6-S2-05: _confirm_one conditional UPDATE does NOT overwrite a concurrently interrupted row
        mc, _ = self.hub.s.enqueue("lead-1", "cas test", frm="peer-1")
        self.hub.s.x("UPDATE messages SET state='interrupted', turn_id='pty-cas-1', delivered_at=? WHERE id=?", (old_ts, mc["id"]))
        stale_row = dict(self.hub.s.message(mc["id"]), state="delivering")
        self.hub.t._confirm_one(stale_row)
        self.assertEqual(self.hub.s.message(mc["id"])["state"], "interrupted")

        # V5-S2-07: Runner._kill fails CLOSED when pid_start is None (never signals os.killpg!)
        killed_null = []
        orig_killpg = runner.os.killpg
        try:
            runner.os.killpg = lambda p, sig: killed_null.append((p, sig))
            self.assertFalse(self.hub.r._kill(os.getpid(), pid_start=None))
        finally:
            runner.os.killpg = orig_killpg
        self.assertEqual(killed_null, [])

        # V5-S2-06 (Runner.interrupt): releases _COLLAR_LOCK BEFORE pipe.close() and _kill()
        self.hub.s.add_agent({
            "id": "m-int-v7", "project": "alpha", "title": "M Int V7", "provider": "claude",
            "account": "a1", "mode": "managed", "session_id": "sid-int-v7", "cwd": self.tmp.name, "state": "busy",
        })
        mi, _ = self.hub.s.enqueue("m-int-v7", "running", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id='t-int-v7', pid=?, pid_start=? WHERE id=?",
                     (os.getpid(), 1, mi["id"]))
        int_lock_free = []
        class CloseSpy:
            def close(self):
                got = []
                def probe():
                    acq = collar._COLLAR_LOCK.acquire(blocking=False)
                    if acq:
                        collar._COLLAR_LOCK.release()
                    got.append(acq)
                t = threading.Thread(target=probe)
                t.start(); t.join()
                int_lock_free.append(got[0])
        self.hub.r._stdin = getattr(self.hub.r, "_stdin", {})
        self.hub.r._stdin["t-int-v7"] = CloseSpy()
        self.hub.r.interrupt("m-int-v7")
        self.assertEqual(int_lock_free, [True])

        # V5-S2-03 (Runner.start_turn): re-checks attachments under _COLLAR_LOCK right before Popen!
        up_sp = save_upload(b"\x89PNG\r\n\x1a\nspawnatt", "image/png", agent_id="peer-1", project_id="alpha")
        m_sp, _ = self.hub.s.enqueue("m-int-v7", "with img", frm="peer-1", attachments=[up_sp["id"]])
        spawned_sp = []
        orig_auth_att = self.hub.r._authorized_attachments
        orig_popen = runner.subprocess.Popen
        calls_auth = [0]
        try:
            def spy_auth_att(msgs_a, aid_a):
                calls_auth[0] += 1
                res = orig_auth_att(msgs_a, aid_a)
                if calls_auth[0] == 1:
                    collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT"})
                return res
            self.hub.r._authorized_attachments = spy_auth_att
            runner.subprocess.Popen = lambda argv, *a, **kw: (
                spawned_sp.append(argv) if (argv and argv[0] == "claude") else orig_popen(argv, *a, **kw)
            )
            self.hub.r.start_turn(self.hub.s.agent("m-int-v7"))
        finally:
            self.hub.r._authorized_attachments = orig_auth_att
            runner.subprocess.Popen = orig_popen
            collar.set_collar(self.hub, "peer-1", {"mode": "OPEN"})
        self.assertEqual(spawned_sp, [])
        self.assertEqual(self.hub.s.message(m_sp["id"])["state"], "queued")

        # V5-S2-04: title-only work_update records contributor in source_agents -> team.view masks title when blinded
        w_t = fleet.work_add(self.hub, {"project": "alpha", "title": "initial owner title", "from": "owner"})
        fleet.work_update(self.hub, w_t["id"], {"from": "blind-1", "title": "SECRET_TITLE_ONLY_V7"})
        fleet.work_update(self.hub, w_t["id"], {"from": "owner", "status": "done"})
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        tv = team.view(self.hub, "alpha", hours=24.0)
        self.assertNotIn("SECRET_TITLE_ONLY_V7", json.dumps(tv))

        # V6-S2-06: concurrent check_cmd modification during run_check() refuses marking work item done!
        w_chk = fleet.work_add(self.hub, {"project": "alpha", "title": "checked item", "check": "true", "from": "owner"})
        orig_rc = fleet.run_check
        try:
            def race_check(hub_arg, w_arg):
                hub_arg.s.x("UPDATE work SET check_cmd='false' WHERE id=?", (w_chk["id"],))
                return True, "exit 0"
            fleet.run_check = race_check
            with self.assertRaises(PermissionError):
                fleet.work_update(self.hub, w_chk["id"], {"from": "owner", "status": "done"})
        finally:
            fleet.run_check = orig_rc
        self.assertNotEqual(fleet.work_item(self.hub, w_chk["id"])["status"], "done")

        # F14b: retention preserves deleted note author onto work.source_agents AND unresolved [n999999] fails closed!
        self.hub.s.x(
            "INSERT INTO notes(project,agent,text,created_at,kind) VALUES('alpha','blind-1','old secret note','2020-01-01T00:00:00Z','note')"
        )
        nid_old = self.hub.s.one("SELECT MAX(id) id FROM notes")["id"]
        w_ref = fleet.work_add(self.hub, {"project": "alpha", "title": "cites old note", "detail": f"derived [n{nid_old}] SECRET_RET_V7", "from": "owner"})
        retention.sweep_rows(self.hub.s, {**retention.DEFAULTS, "notes_days": 1, "notes_keep": 0,
                                          "events_days": 0, "events_per_agent": 0, "messages_days": 0,
                                          "notifications_days": 0, "jobs_days": 0, "broadcasts_days": 0, "memory_sessions": 0})
        self.assertIsNone(self.hub.s.one("SELECT id FROM notes WHERE id=?", (nid_old,)))
        w_after = fleet.work_item(self.hub, w_ref["id"])
        self.assertIn("blind-1", json.loads(w_after["source_agents"]))
        self.assertEqual(w_after["detail"], collar.REDACTED_MARKER)
        # Unresolved legacy [n999999] with empty source_agents also fails closed when any collar is active
        w_unres = fleet.work_add(self.hub, {"project": "alpha", "title": "legacy orphan cite", "detail": "orphan [n999999] SECRET_ORPHAN_V7", "from": "owner"})
        self.assertEqual(fleet.work_item(self.hub, w_unres["id"])["detail"], collar.REDACTED_MARKER)

        # V6-S2-09: collar.break_glass commits SQLite BEFORE appending verified ledger entry (failed DB commit -> 0 ledger entries!)
        collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True})
        bg_scope = f"v7-bg-fail-{storemod.new_id('s')}"
        orig_bump = collar._bump_generation
        try:
            def fail_tx(_store):
                raise RuntimeError("simulated db commit failure")
            collar._bump_generation = fail_tx
            with self.assertRaises(RuntimeError):
                collar.break_glass(self.hub, "peer-1", "test rollback", ledger_scope=bg_scope)
        finally:
            collar._bump_generation = orig_bump
        self.assertEqual(ledger.read_entries(bg_scope), [])
        self.assertTrue(collar.is_locked(self.hub, "peer-1"))
        collar.release_lock(self.hub, "peer-1", exit_kind="CIRCUIT_POP", reason="v7 cleanup")

        # F12a: memory._call_antigravity NEVER catches TypeError from real/pre_spawn-accepting consult to drop pre_spawn!
        from switchboard import antigravity as _agy
        calls_ag = []
        orig_consult = _agy.consult
        try:
            def strict_consult(model, parts, timeout, *, pre_spawn=None):
                calls_ag.append(pre_spawn)
                raise TypeError("internal type error inside consult")
            _agy.consult = strict_consult
            with self.assertRaises(TypeError):
                memory._call_antigravity(
                    self.hub, {"agent": "lead-1"}, "sys", "prompt",
                    {"writer_models": {"antigravity": "gemini-3-pro"}}, {},
                )
        finally:
            _agy.consult = orig_consult
        self.assertEqual(len(calls_ag), 1)
        self.assertTrue(callable(calls_ag[0]))

    def test_77_v8_shard1_gate_ws_cookie_omni_atlas_ingine_and_locked_tx(self):
        """V8 Shard 1 regression: WS Set-Cookie stripping, atlas-ingine panel redaction, global ledger SSE
        per-entry redaction, nested checkpoint masking, watch error provenance, PATCH project unified tx,
        and quota_tick exhaustion selection under _COLLAR_LOCK."""
        import socket
        from switchboard import gate, ingine, ledger

        # 1. OWNER-GATE-COOKIE-DISCLOSURE: WS response head strips sb_owner Set-Cookie (incl. folded lines)
        raw_head = (
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Set-Cookie: sb_owner=LEAK_TOKEN_V8; Path=/; HttpOnly;\r\n"
            b" SameSite=Strict\r\n"
            b"Set-Cookie: theme=dark; Path=/\r\n"
            b"Sec-WebSocket-Accept: abc123==\r\n"
        )
        filt = gate._filter_ws_response_head(raw_head)
        self.assertNotIn(b"sb_owner", filt)
        self.assertNotIn(b"LEAK_TOKEN_V8", filt)
        self.assertIn(b"Set-Cookie: theme=dark; Path=/", filt)
        self.assertIn(b"Sec-WebSocket-Accept: abc123==", filt)

        # End-to-end _tunnel() test over real loopback TCP sockets
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        up_port = srv_sock.getsockname()[1]

        def fake_hub_ws():
            conn, _ = srv_sock.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    b"Set-Cookie: sb_owner=SUPER_SECRET_WS_V8; HttpOnly\r\n"
                    b"Sec-WebSocket-Accept: xyz==\r\n\r\nWS_FRAME_OK"
                )
            finally:
                conn.close()
                srv_sock.close()

        th = threading.Thread(target=fake_hub_ws, daemon=True)
        th.start()
        c_phone, c_gate = socket.socketpair()
        orig_up = gate.UPSTREAM
        orig_sess = gate.phone.session_ok
        try:
            gate.UPSTREAM = f"127.0.0.1:{up_port}"
            gate.phone.session_ok = lambda _sid: True
            g = gate.Gate.__new__(gate.Gate)
            g.command = "GET"
            g.path = "/ws/agents/lead-1"
            g.headers = {"Upgrade": "websocket", "Connection": "Upgrade"}
            g.connection = c_gate
            g.close_connection = False
            g._tunnel("sid-v8")
            c_gate.close()
            received = b""
            c_phone.settimeout(2.0)
            while True:
                chunk = c_phone.recv(4096)
                if not chunk:
                    break
                received += chunk
        finally:
            gate.UPSTREAM = orig_up
            gate.phone.session_ok = orig_sess
            c_phone.close()
            th.join(2.0)
        self.assertIn(b"HTTP/1.1 101 Switching Protocols", received)
        self.assertIn(b"WS_FRAME_OK", received)
        self.assertNotIn(b"sb_owner", received)
        self.assertNotIn(b"SUPER_SECRET_WS_V8", received)

        # 2. F04-OMNI-REPLY-REDACTION + V6-S2-01: panel literally named "atlas-ingine" is NOT exempt,
        # nested checkpoint label/data are masked on state & item events, global ledger SSE redacts per-entry,
        # and watch errors carry source agent ID for delivery-time redaction.
        self.hub.s.add_agent({
            "id": "atlas-ingine", "project": "alpha", "title": "Literal Ingine Panel",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-lit-v8", "cwd": self.tmp.name, "state": "idle",
        })
        collar.set_collar(self.hub, "atlas-ingine", {"mode": "BLIND_UI"})
        cp_secret = {
            "id": "cp-v8", "actor": "atlas-ingine",
            "label": "TOP_SECRET_PROMPT_120_V8",
            "data": {"label": "TOP_SECRET_PROMPT_120_V8"},
        }
        ingine.append_record("ing-lit-v8", {
            "role": "assistant", "agent": "atlas-ingine",
            "text": "SECRET_INGINE_REPLY_V8",
            "items": [{"type": "text", "text": "SECRET_INGINE_REPLY_V8"}],
            "checkpoint": cp_secret,
        })
        st_ai = self.hub.omni.state("atlas-ingine", viewer=None, viewer_verified=False)
        st_dump = json.dumps(st_ai["entries"])
        self.assertNotIn("SECRET_INGINE_REPLY_V8", st_dump)
        self.assertNotIn("TOP_SECRET_PROMPT_120_V8", st_dump)
        self.assertEqual(st_ai["entries"][-1]["checkpoint"]["label"], collar.REDACTED_MARKER)
        self.assertEqual(st_ai["entries"][-1]["checkpoint"]["data"], {})

        # Item SSE event masks nested checkpoint label/data
        ev_item = self.hub.omni.project_event("omni", "item", {
            "agent": "atlas-ingine", "text": "SECRET_ITEM_V8",
            "items": [{"type": "text", "text": "SECRET_ITEM_V8"}],
            "checkpoint": cp_secret,
        })
        self.assertNotIn("SECRET_ITEM_V8", json.dumps(ev_item))
        self.assertNotIn("TOP_SECRET_PROMPT_120_V8", json.dumps(ev_item))
        self.assertEqual(ev_item["checkpoint"]["label"], collar.REDACTED_MARKER)
        self.assertEqual(ev_item["checkpoint"]["data"], {})

        # Global ledger SSE redacts per-entry by actor (blinded redacted, open preserved)
        ev_led = self.hub.omni.project_event("omni", "ledger", {
            "scope": "omni",
            "entry": cp_secret,
            "entries": [
                cp_secret,
                {"id": "cp-open", "actor": "lead-1", "label": "OPEN_LEDGER_OK", "data": {"label": "OPEN_LEDGER_OK"}},
            ],
        })
        self.assertEqual(ev_led["entry"]["label"], collar.REDACTED_MARKER)
        self.assertEqual(ev_led["entry"]["data"], {})
        self.assertEqual(ev_led["entries"][0]["label"], collar.REDACTED_MARKER)
        self.assertEqual(ev_led["entries"][1]["label"], "OPEN_LEDGER_OK")

        # Watch error emit carries source panel ID so project_event redacts it when panel is blinded
        mw_err, _ = self.hub.s.enqueue("lead-1", "watch fail", frm="owner")
        self.hub.s.x("UPDATE messages SET state='failed', error='WATCH_FAIL_SECRET_V8', finished_at=? WHERE id=?",
                     (storemod.now(), mw_err["id"]))
        sid_g = self.hub.omni.state("omni")["session_id"]
        q_g = self.hub.omni.subscribe("omni")
        try:
            with self.hub.omni.lock:
                self.hub.omni.watches[mw_err["id"]] = {
                    "scope": "omni", "sid": sid_g, "agent": "lead-1", "item_id": "it-werr",
                    "channel": "text", "label": "watch fail", "started_at": time.time() - 1,
                    "last_stream_text": "", "last_state": "queued", "baseline_text": "",
                }
            self.hub.omni.poll_watches()
            err_evs = []
            while not q_g.empty():
                e = q_g.get_nowait()
                if e["event"] == "error":
                    err_evs.append(e["data"])
        finally:
            self.hub.omni.unsubscribe("omni", q_g)
        self.assertEqual(len(err_evs), 1)
        self.assertEqual(err_evs[0].get("agent"), "lead-1")
        # Now blind lead-1 and confirm delivery-time projection scrubs the queued watch error!
        collar.set_collar(self.hub, "lead-1", {"mode": "BLIND_UI"})
        proj_err = self.hub.omni.project_event("omni", "error", err_evs[0])
        self.assertEqual(proj_err["error"], collar.REDACTED_MARKER)
        self.assertTrue(proj_err.get("redacted"))
        collar.set_collar(self.hub, "lead-1", {"mode": "OPEN"})

        # 3. F04-PROJECT-WRITE-RACE: PATCH /api/projects/<id> enters store.tx() BEFORE check_egress inside _COLLAR_LOCK
        tx_inside_egress = []
        orig_egress = collar.check_egress
        try:
            def spy_egress(h, snd, ep, **kw):
                if ep == "project":
                    tx_inside_egress.append(bool(h.s.db.in_transaction))
                return orig_egress(h, snd, ep, **kw)
            collar.check_egress = spy_egress
            c_ok, _ = self._req("PATCH", "/api/projects/alpha", {"goal": "v8 unified tx"})
            self.assertEqual(c_ok, 200)
            self.assertEqual(tx_inside_egress, [True])
            # Denied mutation from a sealed maintainer logs canonical audit event cleanly
            collar.set_collar(self.hub, "sb-dev", {"mode": "AIRLOCK_1BIT"})
            c_den, _ = self._req("PATCH", "/api/projects/alpha", {"goal": "nope"}, agent="sb-dev")
            self.assertEqual(c_den, 409)
            blk = self.hub.s.one(
                "SELECT text FROM events WHERE agent='sb-dev' AND kind='collar_egress_blocked' ORDER BY id DESC LIMIT 1"
            )
            self.assertIsNotNone(blk)
            self.assertIn('"endpoint":"PATCH:/api/projects/<id>"', blk["text"])
            collar.set_collar(self.hub, "sb-dev", {"mode": "OPEN"})
            # Concurrent seal arriving between _guard check and do_PATCH is caught inside do_PATCH's unified locked tx and still audited!
            def racing_egress(h, snd, ep, **kw):
                if ep == "project" and snd == "sb-dev":
                    tx_inside_egress.append(bool(h.s.db.in_transaction))
                res = orig_egress(h, snd, ep, **kw)
                if ep == "PATCH:/api/projects/<id>" and snd == "sb-dev":
                    collar.set_collar(h, "sb-dev", {"mode": "AIRLOCK_1BIT"})
                return res
            collar.check_egress = racing_egress
            c_race, _ = self._req("PATCH", "/api/projects/alpha", {"goal": "raced_nope"}, agent="sb-dev")
            self.assertEqual(c_race, 409)
            self.assertEqual(self.hub.s.project("alpha")["goal"], "v8 unified tx")
            blk2 = self.hub.s.one(
                "SELECT text FROM events WHERE agent='sb-dev' AND kind='collar_egress_blocked' ORDER BY id DESC LIMIT 1"
            )
            self.assertIsNotNone(blk2)
            self.assertIn('"endpoint":"project"', blk2["text"])
            self.assertEqual(tx_inside_egress, [True, True])
            collar.set_collar(self.hub, "sb-dev", {"mode": "OPEN"})
        finally:
            collar.check_egress = orig_egress

        # 4. F07-NOTIFICATION-REDACTION: quota_tick() calls agent_exhausted() while holding _COLLAR_LOCK
        lock_held_in_ex = []
        orig_running = self.hub.t.running
        orig_ex = self.hub.agent_exhausted
        try:
            self.hub.t.running = lambda aid: aid == "blind-1"
            def spy_ex(a, use=None):
                if a["id"] == "blind-1":
                    # Non-blocking acquire from a second thread fails iff _COLLAR_LOCK is held by current thread!
                    other_got = []
                    def probe():
                        got = collar._COLLAR_LOCK.acquire(blocking=False)
                        if got:
                            collar._COLLAR_LOCK.release()
                        other_got.append(got)
                    pt = threading.Thread(target=probe)
                    pt.start()
                    pt.join(2.0)
                    lock_held_in_ex.append(other_got == [False])
                    return {"kind": "out_of_context", "source": "screen", "reason": "CTX_RAW_SECRET_V8"}
                return None
            self.hub.agent_exhausted = spy_ex
            self.hub.quota_tick()
        finally:
            self.hub.t.running = orig_running
            self.hub.agent_exhausted = orig_ex
        self.assertEqual(lock_held_in_ex, [True])

    def test_78_v8_shard2_sterile_f13b_f14b_interrupt_io_fifo_omni_recovery(self):
        """V8 Shard 2 regression: direct sterile strips persona/model, F13b zero stale brief on drift,
        F14b unresolved cite masked even with non-empty source_agents, V5-S2-06 unlocked interrupt I/O
        on HTTP + Hub.send, V6-S2-05 accepted rowcount + unique single turn_ids, F10b SQLite-only batch
        snapshot, V6-S2-09 break_glass outer-tx refusal, V7-S2-01 submit failure cleanup, V7-S2-02 orphan
        null-turn-id recovery, V7-S2-03 FIFO O_NONBLOCK sidecar rejection, V6-S2-06 cleared check_cmd race,
        and V6-S2-04 /api/decisions/<id>/wait redaction."""
        from switchboard import fleet, ingine, ledger, omni as omni_mod, retention

        # 5. F08-F09a: direct sterile submit strips caller-supplied persona and model overrides
        self.hub.s.add_agent({
            "id": "omni-v8", "project": "alpha", "title": "Omni V8",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "model": "pinned-safe-model", "session_id": "ing-v8-s", "cwd": self.tmp.name, "state": "idle",
        })
        collar.set_collar(self.hub, "omni-v8", {"mode": "TRIGGER_ONLY"})
        seen_kw = []
        done_ev = threading.Event()
        orig_health = ingine.health
        orig_stream = ingine.stream_chat
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "srv-default"}
            def spy_stream(url, scope, msgs, **kw):
                seen_kw.append((msgs, kw.get("model"), kw.get("persona"), kw.get("sterile")))
                return {"text": "ok", "reasoning": "", "model": "pinned-safe-model",
                        "usage": {}, "items": [], "elapsed_s": 0.01, "cancelled": False}
            ingine.stream_chat = spy_stream
            self.hub.omni.submit(
                {"agent": "omni-v8", "text": "BIT:1", "persona": "ATTACKER_PERSONA", "model": "ATTACKER_MODEL"},
                actor="lead-1", viewer_verified=True,
                on_complete=lambda ok, **kw: done_ev.set(),
            )
            self.assertTrue(done_ev.wait(timeout=5.0))
        finally:
            ingine.health = orig_health
            ingine.stream_chat = orig_stream
        self.assertEqual(len(seen_kw), 1)
        self.assertEqual(seen_kw[0][0], [{"role": "user", "content": "BIT:1"}])
        self.assertEqual(seen_kw[0][1], "pinned-safe-model")
        self.assertIsNone(seen_kw[0][2])
        self.assertTrue(seen_kw[0][3])

        # 6. F13b: generation drift before run() writes ZERO stale brief to destination transcript
        self.hub.s.add_agent({
            "id": "omni-f13b", "project": "alpha", "title": "Omni F13b",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-v8-f13b", "cwd": self.tmp.name, "state": "idle",
        })
        captured_targets = []
        requeued_flags = []
        orig_thread = threading.Thread
        orig_health = ingine.health
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            class DeferredThread:
                def __init__(self, target=None, daemon=None):
                    self._target = target
                def start(self):
                    captured_targets.append(self._target)
                def is_alive(self):
                    return False
            threading.Thread = DeferredThread
            self.hub.omni.submit(
                {"agent": "omni-f13b", "text": "STALE_BRIEF_TEXT_V8"},
                actor="owner",
                on_complete=lambda ok, **kw: requeued_flags.append(bool(kw.get("requeue"))),
            )
        finally:
            threading.Thread = orig_thread
            ingine.health = orig_health
        # Before run() executes, NOTHING was written to chat!
        self.assertIsNone(ingine.path_for("ing-v8-f13b"))
        # Mutate collar (bumps generation) before worker runs
        collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI"})
        self.assertEqual(len(captured_targets), 1)
        captured_targets[0]()
        # Worker detected drift -> requeued AND still ZERO stale brief written to transcript!
        self.assertEqual(requeued_flags, [True])
        self.assertIsNone(ingine.path_for("ing-v8-f13b"))
        self.assertNotIn("omni-f13b", self.hub.omni.active)
        collar.set_collar(self.hub, "peer-1", {"mode": "OPEN"})

        # 7. F14b: unresolved citation remains masked even when source_agents is non-empty (retention migrated open note)
        self.hub.s.x(
            "INSERT INTO notes(project,agent,text,created_at,kind) VALUES('alpha','lead-1','open note','2020-01-01T00:00:00Z','note')"
        )
        nid_open = self.hub.s.one("SELECT MAX(id) id FROM notes")["id"]
        w_two = fleet.work_add(self.hub, {
            "project": "alpha", "title": "two cites",
            "detail": f"derived [n{nid_open}, n999888] SECRET_SECOND_CITE_V8", "from": "owner",
        })
        retention.sweep_rows(self.hub.s, {**retention.DEFAULTS, "notes_days": 1, "notes_keep": 0,
                                          "events_days": 0, "events_per_agent": 0, "messages_days": 0,
                                          "notifications_days": 0, "jobs_days": 0, "broadcasts_days": 0, "memory_sessions": 0})
        w_two_after = fleet.work_item(self.hub, w_two["id"])
        self.assertIn("lead-1", json.loads(w_two_after["source_agents"]))
        self.assertEqual(w_two_after["detail"], collar.REDACTED_MARKER)

        # 9. V5-S2-06: HTTP /api/agents/<id>/interrupt AND Hub.send(mode='interrupt') release _COLLAR_LOCK BEFORE pipe/kill I/O
        self.hub.s.add_agent({
            "id": "m-int-v8", "project": "alpha", "title": "Managed V8",
            "provider": "claude", "account": "one", "mode": "managed",
            "session_id": None, "cwd": self.tmp.name, "state": "busy",
        })
        io_lock_free = []

        class ProbePipe:
            def close(self):
                got = []
                def probe():
                    ok = collar._COLLAR_LOCK.acquire(blocking=False)
                    if ok:
                        collar._COLLAR_LOCK.release()
                    got.append(ok)
                pt = threading.Thread(target=probe)
                pt.start()
                pt.join(2.0)
                io_lock_free.append(got == [True])

        # (a) HTTP POST /api/agents/m-int-v8/interrupt
        m_i1, _ = self.hub.s.enqueue("m-int-v8", "work 1", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id='t-http-v8', pid=999999, pid_start=NULL WHERE id=?",
                     (m_i1["id"],))
        self.hub.r._stdin = {"t-http-v8": ProbePipe()}
        c_int, _ = self._req("POST", "/api/agents/m-int-v8/interrupt", {})
        self.assertEqual(c_int, 200)
        # (b) Hub.send(mode='interrupt')
        m_i2, _ = self.hub.s.enqueue("m-int-v8", "work 2", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id='t-send-v8', pid=999999, pid_start=NULL WHERE id=?",
                     (m_i2["id"],))
        self.hub.r._stdin = {"t-send-v8": ProbePipe()}
        self.hub.send({"to": "m-int-v8", "body": "interrupt now", "mode": "interrupt"})
        self.assertEqual(io_lock_free, [True, True])

        # 11 & 16. V6-S2-05 + F10b: accepted rowcount check skips _stale_accepted, unique pty-single turn_ids,
        # and _batch_retry_allowed ignores warm cache when durable SQLite snapshot is removed.
        m_acc, _ = self.hub.s.enqueue("lead-1", "stale accepted", frm="owner")
        old_iso = storemod.iso_from_epoch(time.time() - 3600)
        self.hub.s.x("UPDATE messages SET state='interrupted', turn_id='pty-single-old', delivered_at=? WHERE id=?",
                     (old_iso, m_acc["id"]))
        stale_snap = dict(self.hub.s.message(m_acc["id"]), state="delivering", error=None)
        esc_writes = []
        class FakeTermV8:
            def view(self):
                return (False, True, "")
            def composer_tail(self):
                return ""
            def dialog(self):
                return False
            def steady_for(self):
                return 0
            def write(self, s):
                esc_writes.append(s)
        orig_term = self.hub.t.term
        orig_tpath = discovery.transcript_path
        orig_tread = discovery.transcript_read_at
        orig_tacc = discovery.transcript_accepted
        try:
            self.hub.t.term = lambda aid: FakeTermV8() if aid == "lead-1" else None
            discovery.transcript_path = lambda *a, **kw: "/tmp/fake-v8-path"
            discovery.transcript_read_at = lambda *a, **kw: None
            discovery.transcript_accepted = lambda *a, **kw: True
            self.hub.t._confirm_one(stale_snap)
        finally:
            self.hub.t.term = orig_term
            discovery.transcript_path = orig_tpath
            discovery.transcript_read_at = orig_tread
            discovery.transcript_accepted = orig_tacc
        self.assertEqual(esc_writes, [])

        # F10b: removing durable SQLite snapshot fails closed immediately even with warm _turn_batches cache
        m_dur, _ = self.hub.s.enqueue("lead-1", "dur check", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id='pty-batch-v8' WHERE id=?", (m_dur["id"],))
        self.hub.t._save_turn_batch("pty-batch-v8", [m_dur["id"]], False)
        self.assertTrue(self.hub.t._batch_retry_allowed("lead-1", "pty-batch-v8", m_dur["id"]))
        self.hub.s.set_setting("pty_turn_batches", {})  # durable SQLite snapshot removed; warm memory cache still had entry
        self.assertFalse(self.hub.t._batch_retry_allowed("lead-1", "pty-batch-v8", m_dur["id"]))

        # V6-S2-05: single-message delivery generates fresh unique pty-single-* turn_id on each attempt
        m_s1, _ = self.hub.s.enqueue("lead-1", "single try", frm="owner")
        class DeliverTerm:
            def __init__(self):
                self.written = []
            def view(self):
                return (True, False, "")
            def dialog(self):
                return False
            def steady_for(self):
                return 10
            def write(self, s):
                self.written.append(s)
            def composer_tail(self):
                return ""
        orig_term = self.hub.t.term
        orig_sleep = time.sleep
        try:
            self.hub.t.term = lambda aid: DeliverTerm() if aid == "lead-1" else None
            time.sleep = lambda _s: None
            self.hub.t._deliver_one(self.hub.s.agent("lead-1"))
            t1 = self.hub.s.message(m_s1["id"])["turn_id"]
            self.hub.s.x("UPDATE messages SET state='queued', turn_id=NULL WHERE id=?", (m_s1["id"],))
            self.hub.t._deliver_one(self.hub.s.agent("lead-1"))
            t2 = self.hub.s.message(m_s1["id"])["turn_id"]
        finally:
            self.hub.t.term = orig_term
            time.sleep = orig_sleep
        self.assertTrue(t1.startswith("pty-single-"))
        self.assertTrue(t2.startswith("pty-single-"))
        self.assertNotEqual(t1, t2)

        # 12. V6-S2-09: collar.break_glass refuses to run inside an active outer Store.tx() (0 ledger entries written)
        collar.set_collar(self.hub, "peer-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True})
        bg_outer_scope = f"v8-bg-outer-{storemod.new_id('s')}"
        with self.hub.s.tx():
            with self.assertRaises(RuntimeError):
                collar.break_glass(self.hub, "peer-1", "must refuse outer tx", ledger_scope=bg_outer_scope)
        self.assertEqual(ledger.read_entries(bg_outer_scope), [])
        self.assertTrue(collar.is_locked(self.hub, "peer-1"))
        collar.release_lock(self.hub, "peer-1", exit_kind="CIRCUIT_POP", reason="v8 cleanup")

        # 13. V7-S2-01: direct submit() releases self.active[scope] cleanly if transcript append raises
        self.hub.s.add_agent({
            "id": "omni-wfail", "project": "alpha", "title": "Omni WriteFail",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-v8-wfail", "cwd": self.tmp.name, "state": "idle",
        })
        orig_health = ingine.health
        orig_append = ingine.append_record
        orig_stream = ingine.stream_chat
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            def fail_append(*a, **kw):
                raise OSError("disk full")
            ingine.append_record = fail_append
            with self.assertRaises(OSError):
                self.hub.omni.submit({"agent": "omni-wfail", "text": "hello"}, actor="owner")
            self.assertNotIn("omni-wfail", self.hub.omni.active)
            # Subsequent direct turn is NOT blocked!
            ingine.append_record = orig_append
            done2 = threading.Event()
            ingine.stream_chat = lambda *a, **kw: {
                "text": "recovered", "reasoning": "", "model": "m1",
                "usage": {}, "items": [], "elapsed_s": 0.01, "cancelled": False,
            }
            r2 = self.hub.omni.submit(
                {"agent": "omni-wfail", "text": "second try"}, actor="owner",
                on_complete=lambda ok, **kw: done2.set(),
            )
            self.assertTrue(r2["ok"])
            self.assertTrue(done2.wait(timeout=5.0))
        finally:
            ingine.health = orig_health
            ingine.append_record = orig_append
            ingine.stream_chat = orig_stream

        # 14. V7-S2-02: unbound OmniBus(hub) must NOT requeue active claims; bound hub recovery requeues orphaned null-turn claims
        m_orph, _ = self.hub.s.enqueue("omni-wfail", "orphaned omni msg", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id=NULL, delivered_at=? WHERE id=?",
                     (storemod.now(), m_orph["id"]))
        fresh_omni = omni_mod.OmniBus(self.hub)
        self.assertEqual(self.hub.s.message(m_orph["id"])["state"], "delivering")
        self.assertEqual(fresh_omni.recover_orphaned_claims(), 1)
        self.assertEqual(self.hub.s.message(m_orph["id"])["state"], "queued")

        # 15. V7-S2-03: FIFO upload sidecar / upload payload / media sidecar fail immediately via O_NONBLOCK (no hang!)
        fifo_uid = storemod.new_id("u")
        os.makedirs(storemod.UPLOADS, exist_ok=True)
        fifo_meta_path = os.path.join(storemod.UPLOADS, fifo_uid + ".meta.json")
        os.mkfifo(fifo_meta_path, 0o600)
        t0 = time.monotonic()
        doc_f, st_f = storemod.upload_meta_checked(fifo_uid)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual((doc_f, st_f), (None, "corrupt"))

        fifo_mid = storemod.new_id("med")
        idx_dir = os.path.join(ingine.media_root(), ".index")
        os.makedirs(idx_dir, exist_ok=True)
        os.mkfifo(os.path.join(idx_dir, fifo_mid + ".json"), 0o600)
        t0 = time.monotonic()
        mdoc_f, mst_f = ingine.media_meta_checked(fifo_mid)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual((mdoc_f, mst_f), (None, "corrupt"))

        # FIFO upload payload file with valid sidecar -> HTTP 403 immediately (non-blocking)
        fifo_pay_uid = storemod.new_id("u")
        os.mkfifo(os.path.join(storemod.UPLOADS, fifo_pay_uid + ".png"), 0o600)
        storemod._write_upload_meta(fifo_pay_uid, {
            "id": fifo_pay_uid, "media_type": "image/png", "agent_id": "owner", "project_id": "alpha",
            "msg_ids": [], "links": [], "created_at": storemod.now(),
        })
        t0 = time.monotonic()
        c_fifo, _ = self._req("GET", f"/api/uploads/{fifo_pay_uid}")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(c_fifo, 403)

        # 17. V6-S2-06: clearing check_cmd concurrently during run_check() STILL refuses marking work item done
        w_clr = fleet.work_add(self.hub, {
            "project": "alpha", "title": "clear check race", "check": "true", "from": "owner",
        })
        orig_rcheck = fleet.run_check
        try:
            def clearing_check(h, w):
                h.s.x("UPDATE work SET check_cmd=NULL WHERE id=?", (w["id"],))
                return True, "exit 0"
            fleet.run_check = clearing_check
            with self.assertRaises(PermissionError):
                fleet.work_update(self.hub, w_clr["id"], {"status": "done", "from": "owner"})
        finally:
            fleet.run_check = orig_rcheck
        self.assertNotEqual(fleet.work_item(self.hub, w_clr["id"])["status"], "done")

        # 18. V6-S2-04: GET /api/decisions/<id>/wait redacts question/options/answer/choice/token for blinded author
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        did_w = storemod.new_id("dec")
        self.hub.s.x(
            "INSERT INTO decisions(id,project,agent,question,options,state,answer,answered_by,created_at,answered_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (did_w, "alpha", "blind-1", "SECRET_WAIT_Q_V8?", json.dumps(["optA", "optB"]),
             "answered", "SECRET_WAIT_ANS_V8", "owner", storemod.now(), storemod.now()),
        )
        c_dw, b_dw = self._req("GET", f"/api/decisions/{did_w}/wait?timeout=0.1")
        self.assertEqual(c_dw, 200)
        self.assertNotIn("SECRET_WAIT_Q_V8", json.dumps(b_dw))
        self.assertNotIn("SECRET_WAIT_ANS_V8", json.dumps(b_dw))
        self.assertEqual(b_dw.get("choice"), collar.REDACTED_MARKER)
        self.assertEqual(b_dw.get("token"), collar.REDACTED_MARKER)
        self.assertTrue(b_dw.get("redacted"))

    def test_79_v9_final_seven_micro_fixes(self):
        """V9 regression covering all 7 V8-gate micro-fixes across gate.py, omni.py, hub.py, and ingine.py."""
        import socket
        from switchboard import gate, ingine, omni as omni_mod

        # 1. OWNER-GATE-COOKIE-DISCLOSURE: folded continuation Set-Cookie, 100 Continue + 101 WS filter,
        # and header-only 64 KiB cap (header < 64 KiB + trailing frame bytes > 64 KiB total).
        folded = (
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Set-Cookie: \r\n"
            b" sb_owner=FOLDED_SP_V9; HttpOnly\r\n"
            b"Set-Cookie:\r\n"
            b"\tsb_owner=FOLDED_TAB_V9; Path=/\r\n"
            b"Set-Cookie: theme=dark\r\n"
            b" ; Path=/\r\n"
            b"Sec-WebSocket-Accept: v9==\r\n"
        )
        filt = gate._filter_ws_response_head(folded)
        self.assertNotIn(b"sb_owner", filt)
        self.assertNotIn(b"FOLDED_SP_V9", filt)
        self.assertNotIn(b"FOLDED_TAB_V9", filt)
        self.assertIn(b"Set-Cookie: theme=dark", filt)
        self.assertIn(b"Sec-WebSocket-Accept: v9==", filt)

        # End-to-end _tunnel() with 100 Continue (carrying sb_owner) + 101 (carrying folded sb_owner) + >64KiB total with frame bytes
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        up_port = srv_sock.getsockname()[1]
        pad_hdr = b"X-Pad: " + (b"a" * 60000) + b"\r\n"
        trail_frame = b"F" * 10000

        def fake_100_101():
            conn, _ = srv_sock.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 100 Continue\r\n"
                    b"Set-Cookie: sb_owner=LEAK_100_V9; HttpOnly\r\n\r\n"
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    + pad_hdr
                    + b"Set-Cookie:\r\n sb_owner=LEAK_101_V9; HttpOnly\r\n"
                    b"Sec-WebSocket-Accept: ok101==\r\n\r\n"
                    + trail_frame
                )
            finally:
                conn.close()
                srv_sock.close()

        th = threading.Thread(target=fake_100_101, daemon=True)
        th.start()
        c_phone, c_gate = socket.socketpair()
        orig_up = gate.UPSTREAM
        orig_sess = gate.phone.session_ok
        try:
            gate.UPSTREAM = f"127.0.0.1:{up_port}"
            gate.phone.session_ok = lambda _sid: True
            g = gate.Gate.__new__(gate.Gate)
            g.command = "GET"
            g.path = "/ws/agents/lead-1"
            g.headers = {"Upgrade": "websocket", "Connection": "Upgrade"}
            g.connection = c_gate
            g.close_connection = False
            g._tunnel("sid-v9")
            c_gate.close()
            recvd = b""
            c_phone.settimeout(2.0)
            while True:
                chunk = c_phone.recv(65536)
                if not chunk:
                    break
                recvd += chunk
        finally:
            gate.UPSTREAM = orig_up
            gate.phone.session_ok = orig_sess
            c_phone.close()
            th.join(2.0)
        self.assertIn(b"HTTP/1.1 101 Switching Protocols", recvd)
        self.assertIn(trail_frame, recvd)
        self.assertNotIn(b"sb_owner", recvd)
        self.assertNotIn(b"LEAK_100_V9", recvd)
        self.assertNotIn(b"LEAK_101_V9", recvd)

        # 2. F04-OMNI-REPLY-REDACTION + V6-S2-01: _redact_ledger_entry masks key AND item_id on global ledger SSE
        collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
        led_ev = self.hub.omni.project_event("omni", "ledger", {
            "scope": "omni",
            "entry": {
                "id": "le-1", "actor": "blind-1",
                "key": "/secret/path/repair.py", "item_id": "pytest -k secret_cmd",
                "label": "SECRET_LBL", "data": {"cmd": "secret"},
            },
            "entries": [{
                "id": "le-2", "actor": "blind-1",
                "key": "SECRET_FACT_KEY", "item_id": "SECRET_FACT_KEY",
                "label": "SECRET_LBL2", "data": {"x": 1},
            }],
        })
        dump_led = json.dumps(led_ev)
        self.assertNotIn("/secret/path/repair.py", dump_led)
        self.assertNotIn("pytest -k secret_cmd", dump_led)
        self.assertNotIn("SECRET_FACT_KEY", dump_led)
        self.assertEqual(led_ev["entry"]["key"], collar.REDACTED_MARKER)
        self.assertEqual(led_ev["entry"]["item_id"], collar.REDACTED_MARKER)
        self.assertEqual(led_ev["entries"][0]["key"], collar.REDACTED_MARKER)
        self.assertEqual(led_ev["entries"][0]["item_id"], collar.REDACTED_MARKER)

        # 3. V8-S2-01 & V5-S2-06: POST /api/omni/prompt completes fast (<0.5s, zero lock deadlock on ready_ev)
        # AND routed @agent prompt hitting default_mode='interrupt' executes _interrupt_io with _COLLAR_LOCK FREE!
        self.hub.s.add_agent({
            "id": "omni-v9", "project": "alpha", "title": "Omni V9",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-v9-fast", "cwd": self.tmp.name, "state": "idle",
        })
        orig_health = ingine.health
        orig_stream = ingine.stream_chat
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            ingine.stream_chat = lambda *a, **kw: {
                "text": "fast ok", "reasoning": "", "model": "m1",
                "usage": {}, "items": [], "elapsed_s": 0.01, "cancelled": False,
            }
            t0 = time.monotonic()
            st_p, body_p = self._req("POST", "/api/omni/prompt", {"agent": "omni-v9", "text": "hello v9"})
            dt_p = time.monotonic() - t0
            self.assertEqual(st_p, 200)
            self.assertTrue(body_p.get("ok"))
            self.assertLess(dt_p, 0.5)
        finally:
            ingine.health = orig_health
            ingine.stream_chat = orig_stream

        # Routed @agent with default_mode='interrupt' via HTTP POST /api/omni/prompt -> _interrupt_io runs UNLOCKED!
        self.hub.s.add_agent({
            "id": "m-route-v9", "project": "alpha", "title": "Managed Route V9",
            "provider": "claude", "account": "one", "mode": "managed",
            "default_mode": "interrupt", "session_id": None, "cwd": self.tmp.name, "state": "busy",
        })
        m_r, _ = self.hub.s.enqueue("m-route-v9", "running turn", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id='t-route-v9', pid=999999, pid_start=NULL WHERE id=?",
                     (m_r["id"],))
        route_lock_free = []

        class RouteProbePipe:
            def close(self):
                got = []
                def probe():
                    ok = collar._COLLAR_LOCK.acquire(blocking=False)
                    if ok:
                        collar._COLLAR_LOCK.release()
                    got.append(ok)
                pt = threading.Thread(target=probe)
                pt.start()
                pt.join(2.0)
                route_lock_free.append(got == [True])

        self.hub.r._stdin = {"t-route-v9": RouteProbePipe()}
        st_rt, body_rt = self._req("POST", "/api/omni/prompt", {"scope": "omni", "text": "@m-route-v9 interrupt me"})
        self.assertEqual(st_rt, 200)
        self.assertEqual(body_rt.get("routed_to"), "m-route-v9")
        self.assertEqual(route_lock_free, [True])

        # 4. V7-S2-01: Event allocation failure immediately after reserving self.active[scope] releases self.active[scope]
        self.hub.s.add_agent({
            "id": "omni-evfail", "project": "alpha", "title": "Omni EvFail",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-v9-evfail", "cwd": self.tmp.name, "state": "idle",
        })
        orig_health = ingine.health
        orig_event = threading.Event
        ev_calls = [0]
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            def failing_second_event(*a, **kw):
                ev_calls[0] += 1
                if ev_calls[0] == 2:
                    raise RuntimeError("injected Event allocation failure")
                return orig_event(*a, **kw)
            threading.Event = failing_second_event
            with self.assertRaises(RuntimeError):
                self.hub.omni.submit({"agent": "omni-evfail", "text": "boom"}, actor="owner")
        finally:
            threading.Event = orig_event
            ingine.health = orig_health
        self.assertNotIn("omni-evfail", self.hub.omni.active)

        # 5. V7-S2-02: Hub.start() fails on EADDRINUSE WITHOUT requeuing live hub's delivering claim
        m_live, _ = self.hub.s.enqueue("omni-evfail", "live active claim", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id=NULL, delivered_at=? WHERE id=?",
                     (storemod.now(), m_live["id"]))
        second_hub = Hub(self.store)
        self.assertEqual(self.hub.s.message(m_live["id"])["state"], "delivering")
        with self.assertRaises(OSError):
            second_hub.start(host="127.0.0.1", port=self.port)  # already bound by self.srv!
        self.assertEqual(self.hub.s.message(m_live["id"])["state"], "delivering")

        # 6. V8-S2-02: ingine.append_record rejects FIFO (with or without reader) and symlink immediately (<0.5s, no block!)
        fifo_sid = "v9-fifo-sid"
        fifo_tr = ingine.ensure_session_path(fifo_sid)
        os.mkfifo(fifo_tr, 0o600)
        t0 = time.monotonic()
        with self.assertRaises((OSError, PermissionError)):
            ingine.append_record(fifo_sid, {"role": "user", "text": "no hang"})
        self.assertLess(time.monotonic() - t0, 0.5)
        # Even with a live reader open on the FIFO, S_ISREG check rejects immediately with PermissionError
        r_fifo_fd = os.open(fifo_tr, os.O_RDONLY | os.O_NONBLOCK)
        try:
            t0 = time.monotonic()
            with self.assertRaises(PermissionError):
                ingine.append_record(fifo_sid, {"role": "user", "text": "reader open"})
            self.assertLess(time.monotonic() - t0, 0.5)
        finally:
            os.close(r_fifo_fd)
        sym_sid = "v9-sym-sid"
        os.symlink(os.path.join(self.tmp.name, "sym_target.jsonl"), ingine.ensure_session_path(sym_sid))
        with self.assertRaises(OSError):
            ingine.append_record(sym_sid, {"role": "user", "text": "no symlink"})

        # 7. V8-S2-03: save_media_to_project closes non-regular payload fd EXACTLY ONCE (never double-closes)
        meta_fifo = ingine.save_media(b"1234", "text/plain", project="alpha", agent="omni",
                                      name="f.txt", uploaded_by="owner")
        os.unlink(meta_fifo["path"])
        os.mkfifo(meta_fifo["path"], 0o600)
        closed_fds = []
        orig_close = os.close
        orig_open = os.open
        payload_fds = []
        try:
            def spy_open(path, flags, *args, **kw):
                fd = orig_open(path, flags, *args, **kw)
                if path == meta_fifo["path"]:
                    payload_fds.append(fd)
                return fd
            def spy_close(fd):
                if payload_fds:
                    closed_fds.append(fd)
                return orig_close(fd)
            # Bypass media_meta_checked lstat by calling save_media_to_project with a race-swapped FIFO
            orig_checked = ingine.media_meta_checked
            ingine.media_meta_checked = lambda mid: (meta_fifo, "ok") if mid == meta_fifo["id"] else orig_checked(mid)
            os.open = spy_open
            os.close = spy_close
            with self.assertRaises(PermissionError):
                ingine.save_media_to_project(meta_fifo["id"], self.tmp.name, hub=self.hub)
        finally:
            os.open = orig_open
            os.close = orig_close
            ingine.media_meta_checked = orig_checked
        self.assertEqual(len(payload_fds), 1)
        self.assertEqual(closed_fds.count(payload_fds[0]), 1)

    def test_80_v10_final_five_fixes_and_fchmod_advisory(self):
        """V10 regression: gate.py split-delimiter 65535/65536/65537 boundary, unbound Hub.start() no-op
        recovery vs bound start recovery, strict _COLLAR_LOCK -> store.lock -> omni.lock hierarchy,
        routed Omni expected_gen + media_ids atomic enqueue verification, atomic first-use _scope_session_id,
        and ingine.append_record fchmod-before-write error propagation."""
        import io
        import socket
        from switchboard import gate, ingine, omni as omni_mod

        # 1. OWNER-GATE-COOKIE-DISCLOSURE: split \r\n\r\n across TCP chunks for 65535, 65536 (PASS) and 65537 (502)
        def _run_tunnel_split(head_len, split_after, trail=b"WS_OK_V10"):
            prefix = (
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Set-Cookie: sb_owner=SPLIT_LEAK_V10; HttpOnly\r\n"
                b"Sec-WebSocket-Accept: v10==\r\n"
                b"X-Pad: "
            )
            pad_len = head_len - len(prefix)
            assert pad_len >= 0
            raw_head = prefix + (b"x" * pad_len)
            assert len(raw_head) == head_len
            delim = b"\r\n\r\n"
            c1 = raw_head + delim[:split_after]
            c2 = delim[split_after:] + trail

            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_sock.bind(("127.0.0.1", 0))
            srv_sock.listen(1)
            up_port = srv_sock.getsockname()[1]

            def fake_up():
                conn, _ = srv_sock.accept()
                try:
                    conn.recv(4096)
                    conn.sendall(c1)
                    time.sleep(0.015)
                    conn.sendall(c2)
                except OSError:
                    pass
                finally:
                    conn.close()
                    srv_sock.close()

            th = threading.Thread(target=fake_up, daemon=True)
            th.start()
            c_phone, c_gate = socket.socketpair()
            json_resp = []
            orig_up = gate.UPSTREAM
            orig_sess = gate.phone.session_ok
            try:
                gate.UPSTREAM = f"127.0.0.1:{up_port}"
                gate.phone.session_ok = lambda _sid: True
                g = gate.Gate.__new__(gate.Gate)
                g.command = "GET"
                g.path = "/ws/agents/lead-1"
                g.headers = {"Upgrade": "websocket", "Connection": "Upgrade"}
                g.connection = c_gate
                g.close_connection = False
                g._json = lambda code, obj, *_a, **_kw: json_resp.append((code, obj))
                g._tunnel("sid-v10")
                c_gate.close()
                recvd = b""
                c_phone.settimeout(2.0)
                while True:
                    chunk = c_phone.recv(65536)
                    if not chunk:
                        break
                    recvd += chunk
            finally:
                gate.UPSTREAM = orig_up
                gate.phone.session_ok = orig_sess
                c_phone.close()
                th.join(2.0)
            return json_resp, recvd

        for hlen in (65535, 65536):
            for split_at in (1, 2, 3):
                jres, got = _run_tunnel_split(hlen, split_at)
                self.assertEqual(jres, [], f"unexpected error for len={hlen} split={split_at}: {jres}")
                self.assertIn(b"HTTP/1.1 101 Switching Protocols", got)
                self.assertIn(b"WS_OK_V10", got)
                self.assertNotIn(b"sb_owner", got)
                self.assertNotIn(b"SPLIT_LEAK_V10", got)
        for split_at in (0, 1, 2, 3):
            jres, got = _run_tunnel_split(65537, split_at)
            self.assertEqual([c for c, _ in jres], [502], f"65537 split={split_at} must fail 502")
            self.assertEqual(got, b"")

        # 2. V7-S2-02: default unbound Hub.start() (port=None) does NOT bind or touch live delivering claims;
        # bound Hub.start(port=0) DOES recover orphaned claims after binding.
        self.hub.s.add_agent({
            "id": "omni-v10-bind", "project": "alpha", "title": "Omni V10 Bind",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": "ing-v10-bind", "cwd": self.tmp.name, "state": "idle",
        })
        m_bnd, _ = self.hub.s.enqueue("omni-v10-bind", "active hub claim", frm="owner")
        self.hub.s.x("UPDATE messages SET state='delivering', turn_id=NULL, delivered_at=? WHERE id=?",
                     (storemod.now(), m_bnd["id"]))
        unbound_hub = Hub(self.store)
        unbound_hub.loop = lambda *_a, **_kw: None
        unbound_hub.vast.start_loop = lambda: None
        try:
            srv_none = unbound_hub.start()  # default port=None -> unbound!
            self.assertIsNone(srv_none)
            self.assertFalse(unbound_hub._http_bound)
            unbound_hub.omni.poll_watches()
            self.assertEqual(self.hub.s.message(m_bnd["id"])["state"], "delivering")
        finally:
            unbound_hub.stop()
        bound_hub = Hub(self.store)
        bound_hub.loop = lambda *_a, **_kw: None
        bound_hub.vast.start_loop = lambda: None
        try:
            srv_ok = bound_hub.start(host="127.0.0.1", port=0)
            self.assertIsNotNone(srv_ok)
            self.assertTrue(bound_hub._http_bound)
            self.assertEqual(self.hub.s.message(m_bnd["id"])["state"], "queued")
        finally:
            bound_hub.stop()

        # 3. V9-S2-01: strict lock hierarchy (_COLLAR_LOCK -> store.lock -> omni.lock) under concurrent route + recovery
        tls = threading.local()
        inversions = []

        class _TrackLock:
            def __init__(self, inner, rank, name):
                self._inner = inner
                self._rank = rank
                self._name = name
            def acquire(self, *a, **kw):
                held = getattr(tls, "held", [])
                if any(r > self._rank for r, _ in held):
                    inversions.append((list(held), (self._rank, self._name)))
                ok = self._inner.acquire(*a, **kw)
                if ok:
                    tls.held = held + [(self._rank, self._name)]
                return ok
            def release(self):
                held = getattr(tls, "held", [])
                for i in range(len(held) - 1, -1, -1):
                    if held[i][1] == self._name:
                        tls.held = held[:i] + held[i + 1:]
                        break
                return self._inner.release()
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *a):
                self.release()
                return False

        orig_slock = self.hub.s.lock
        orig_olock = self.hub.omni.lock
        try:
            self.hub.s.lock = _TrackLock(orig_slock, 1, "store.lock")
            self.hub.omni.lock = _TrackLock(orig_olock, 2, "omni.lock")
            errs = []
            def do_route():
                try:
                    for i in range(5):
                        self.hub.omni.submit({"scope": "omni", "text": f"@lead-1 lock check {i}"}, actor="owner")
                except Exception as e:
                    errs.append(e)
            def do_recover():
                try:
                    for _ in range(10):
                        self.hub.omni.recover_orphaned_claims()
                except Exception as e:
                    errs.append(e)
            t_r = threading.Thread(target=do_route)
            t_c = threading.Thread(target=do_recover)
            t_r.start(); t_c.start()
            t_r.join(5.0); t_c.join(5.0)
            self.assertFalse(t_r.is_alive() or t_c.is_alive())
            self.assertEqual(errs, [])
        finally:
            self.hub.s.lock = orig_slock
            self.hub.omni.lock = orig_olock
        self.assertEqual(inversions, [])

        # 4. V9-S2-02: routed Omni prompt preserves expected_gen + media_ids into Hub.send() atomic enqueue tx;
        # collar change between routing authorization and Hub.send() fails closed with zero rows enqueued!
        collar.set_collar(self.hub, "blind-1", {"mode": "OPEN"})
        med_v10 = ingine.save_media(b"secret-media-v10", "text/plain", project="alpha", agent="blind-1",
                                    name="note.txt", uploaded_by="blind-1")
        before_cnt = self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='lead-1'")["n"]
        orig_send = self.hub.send
        try:
            def racing_send(body, **kw):
                # Simulate collar tightening on media owner AFTER _route_to_switchboard_agent authorized target_atts
                collar.set_collar(self.hub, "blind-1", {"mode": "BLIND_UI"})
                return orig_send(body, **kw)
            self.hub.send = racing_send
            with self.assertRaises(PermissionError):
                self.hub.omni.submit(
                    {"scope": "omni", "text": "@lead-1 inspect media", "attachments": [med_v10["id"]]},
                    actor="owner",
                )
        finally:
            self.hub.send = orig_send
        after_cnt = self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='lead-1'")["n"]
        self.assertEqual(after_cnt, before_cnt)
        # Even without expected_gen, Hub.send(..., media_ids=[med_v10["id"]]) re-verifies media access inside tx!
        with self.assertRaises(PermissionError):
            self.hub.send({"to": "lead-1", "body": "direct media check", "from": "owner"}, media_ids=[med_v10["id"]])
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='lead-1'")["n"], before_cnt)

        # 5. V9-S2-03: barrier-synchronized concurrent first-use _scope_session_id & POST /api/omni/prompt
        # never splits a fresh scope across two distinct session IDs.
        self.hub.s.x("DELETE FROM settings WHERE key='omni_session_id'")
        self.hub.s.add_agent({
            "id": "omni-v10-fresh", "project": "alpha", "title": "Omni V10 Fresh",
            "provider": "atlas-ingine", "account": "atlas-ingine", "mode": "omni",
            "session_id": None, "cwd": self.tmp.name, "state": "idle",
        })
        orig_health = ingine.health
        orig_stream = ingine.stream_chat
        try:
            ingine.health = lambda *a, **kw: {"ok": True, "url": "http://127.0.0.1:1", "model": "m1"}
            ingine.stream_chat = lambda *a, **kw: {
                "text": "ok", "reasoning": "", "model": "m1",
                "usage": {}, "items": [], "elapsed_s": 0.01, "cancelled": False,
            }
            # (a) Concurrent first-use global omni prompts via HTTP at a 2-thread barrier
            bar = threading.Barrier(2)
            results_g = []
            def fire_global(idx):
                bar.wait(timeout=5.0)
                st_c, body_c = self._req("POST", "/api/omni/prompt", {"scope": "omni", "text": f"@lead-1 hi {idx}"})
                results_g.append((st_c, body_c))
            tg1 = threading.Thread(target=fire_global, args=(1,))
            tg2 = threading.Thread(target=fire_global, args=(2,))
            tg1.start(); tg2.start(); tg1.join(5.0); tg2.join(5.0)
            self.assertEqual(len(results_g), 2)
            self.assertTrue(all(st == 200 for st, _ in results_g))
            sid_g = self.hub.s.setting("omni_session_id")
            self.assertTrue(sid_g)
            chat_g = ingine.read_chat(ingine.path_for(sid_g), limit=50)["entries"]
            texts_g = [e.get("text") for e in chat_g]
            self.assertIn("@lead-1 hi 1", texts_g)
            self.assertIn("@lead-1 hi 2", texts_g)

            # (b) Concurrent first-use on fresh agent with session_id=None
            bar2 = threading.Barrier(2)
            sids_a = []
            def fire_agent(idx):
                bar2.wait(timeout=5.0)
                sids_a.append(omni_mod._scope_session_id(self.hub, "omni-v10-fresh"))
            ta1 = threading.Thread(target=fire_agent, args=(1,))
            ta2 = threading.Thread(target=fire_agent, args=(2,))
            ta1.start(); ta2.start(); ta1.join(5.0); ta2.join(5.0)
            self.assertEqual(len(sids_a), 2)
            self.assertEqual(sids_a[0], sids_a[1])
            self.assertEqual(self.hub.s.agent("omni-v10-fresh")["session_id"], sids_a[0])
        finally:
            ingine.health = orig_health
            ingine.stream_chat = orig_stream

        # 6. Advisory: ingine.append_record calls os.fchmod(fd, 0o600) BEFORE writing bytes and propagates OSError
        fch_sid = "v10-fchmod-fail"
        fch_path = ingine.ensure_session_path(fch_sid)
        orig_fchmod = os.fchmod
        try:
            def deny_fchmod(_fd, _mode):
                raise PermissionError("simulated fchmod failure")
            os.fchmod = deny_fchmod
            with self.assertRaises(PermissionError):
                ingine.append_record(fch_sid, {"role": "user", "text": "NEVER_WRITTEN_BEFORE_FCHMOD"})
        finally:
            os.fchmod = orig_fchmod
        # Zero payload bytes were written because fchmod ran and failed BEFORE os.write!
        self.assertEqual(os.path.getsize(fch_path), 0)

    def test_81_v11_hub_send_owner_media_and_seat_brief_atomicity(self):
        """V11 regression: (1) Hub.send() enforces owner-sender media redaction AND fresh in-tx agent
        project membership for media_ids; (2) rejected sends on a first-use seat enqueue ZERO rows
        (including ZERO seat briefs)."""
        from switchboard import ingine, nodes

        # 1a. V9-S2-02: Owner sender is subject to source-panel media redaction even when recipient is in
        # the same sealed collar_group as the media uploader.
        collar.set_collar(self.hub, "blind-1", {"mode": "AIRLOCK_1BIT", "group": "g-v11"})
        collar.set_collar(self.hub, "blind-2", {"mode": "AIRLOCK_1BIT", "group": "g-v11"})
        med_grp = ingine.save_media(b"sealed-group-media-v11", "text/plain", project="alpha", agent="blind-1",
                                    name="sealed.txt", uploaded_by="blind-1")
        cnt_b2 = self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='blind-2'")["n"]
        with self.assertRaises(PermissionError):
            self.hub.send(
                {"to": "blind-2", "body": "owner forwarding blinded media", "from": "owner"},
                media_ids=[med_grp["id"]],
            )
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='blind-2'")["n"], cnt_b2)
        collar.set_collar(self.hub, "blind-1", {"mode": "OPEN"})
        collar.set_collar(self.hub, "blind-2", {"mode": "OPEN"})

        # 1b. V9-S2-02: Recipient project membership changing mid-send BEFORE the enqueue tx is caught by
        # fresh in-tx agent re-fetch (zero stale snapshot bypass).
        med_alpha = ingine.save_media(b"alpha-only-media-v11", "text/plain", project="alpha", agent="omni",
                                      name="alpha.txt", uploaded_by="owner")
        self.hub.s.add_agent({
            "id": "rcpt-move-v11", "project": "alpha", "title": "Moving Rcpt",
            "provider": "claude", "account": "acct-1", "mode": "terminal",
            "session_id": None, "cwd": self.tmp.name, "state": "idle",
        })
        orig_check_send = collar.check_send
        moved = [False]
        try:
            def move_project_on_second_check(h, snd, to_id, txt, atts=None, **kw):
                res = orig_check_send(h, snd, to_id, txt, atts, **kw)
                if to_id == "rcpt-move-v11" and not moved[0]:
                    moved[0] = True
                    # Mutate recipient's project to 'beta' right before Hub.send()'s enqueue tx opens
                    h.s.set_agent("rcpt-move-v11", project="beta")
                return res
            collar.check_send = move_project_on_second_check
            with self.assertRaises(PermissionError):
                self.hub.send(
                    {"to": "rcpt-move-v11", "body": "media for alpha", "from": "owner"},
                    media_ids=[med_alpha["id"]],
                )
        finally:
            collar.check_send = orig_check_send
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='rcpt-move-v11'")["n"], 0)

        # 2. V10-S2-01: First-use seat with initially empty queue receiving a routed prompt with drifted
        # expected_gen (or unauthorized media) rejects with ZERO queued rows (0 seat briefs, 0 messages).
        self.hub.s.add_agent({
            "id": "alpha-seat-v11", "project": "alpha", "title": "Lead Seat V11",
            "provider": "claude", "account": "acct-1", "mode": "terminal",
            "session_id": None, "cwd": self.tmp.name, "state": "idle", "last_activity": None,
        })
        self.hub.s.set_agent("alpha-seat-v11", last_activity=None)
        nodes.set_seat(self.hub, "alpha", "lead", {"agent": "alpha-seat-v11"})
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='alpha-seat-v11'")["n"], 0)

        cur_gen = collar.generation(self.hub)
        with self.assertRaises(PermissionError):
            self.hub.send(
                {"to": "alpha-seat-v11", "body": "routed prompt after drift", "from": "owner"},
                expected_gen=cur_gen - 1,
            )
        # Strictly ZERO rows in queue — no stranded first-use seat brief!
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='alpha-seat-v11'")["n"], 0)

        # Also rejected via OmniBus.submit() routed prompt when generation drifts mid-route
        orig_send = self.hub.send
        try:
            def drift_before_send(body, **kw):
                collar.set_collar(self.hub, "peer-1", {"mode": "BLIND_UI"})
                return orig_send(body, **kw)
            self.hub.send = drift_before_send
            with self.assertRaises(PermissionError):
                self.hub.omni.submit({"scope": "omni", "text": "@alpha-seat-v11 drifted route"}, actor="owner")
        finally:
            self.hub.send = orig_send
        self.assertEqual(self.hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent='alpha-seat-v11'")["n"], 0)
        collar.set_collar(self.hub, "peer-1", {"mode": "OPEN"})

        # A valid send (matching expected_gen) DOES enqueue the seat brief + message atomically (brief first)
        cur_gen2 = collar.generation(self.hub)
        self.hub.send(
            {"to": "alpha-seat-v11", "body": "valid first contact", "from": "owner"},
            expected_gen=cur_gen2,
        )
        rows_seat = self.hub.s.q("SELECT body, brief_meta FROM messages WHERE to_agent='alpha-seat-v11' ORDER BY rowid")
        self.assertEqual(len(rows_seat), 2)
        self.assertTrue(rows_seat[0].get("brief_meta"))
        self.assertIn("valid first contact", rows_seat[1]["body"])

    def test_82_curtain_fast_path_nonblocking_and_coherent(self):
        """Fast curtain cache serves OPEN keystrokes without blocking on _COLLAR_LOCK, invalidates on mutation/rollback,
        and _deliver_one / pane_deliver release _COLLAR_LOCK before sleep and tmux subprocess I/O."""
        self.assertIsNone(collar.curtain_reason_fast(self.hub, "lead-1"))

        held = threading.Event()
        release = threading.Event()

        def hold_lock():
            with collar._COLLAR_LOCK:
                held.set()
                release.wait(5.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(2.0))
        res_box = []
        probe = threading.Thread(target=lambda: res_box.append(collar.curtain_reason_fast(self.hub, "lead-1")))
        probe.start()
        probe.join(timeout=1.0)
        release.set()
        holder.join(timeout=2.0)
        self.assertFalse(probe.is_alive(), "curtain_reason_fast stalled behind _COLLAR_LOCK for OPEN panel")
        self.assertEqual(res_box, [None])

        collar.set_collar(self.hub, "lead-1", {"mode": "AIRLOCK_1BIT", "logic_only_lock": True, "run_id": "run-fast"})
        self.assertEqual(collar.curtain_reason_fast(self.hub, "lead-1"), collar.LOCK_REFUSAL)
        collar.break_glass(self.hub, "lead-1", reason="fast-path test cleanup")
        collar.set_collar(self.hub, "lead-1", {"mode": "OPEN"})
        self.assertIsNone(collar.curtain_reason_fast(self.hub, "lead-1"))

        try:
            with self.hub.s.tx():
                self.hub.s.set_setting("blind_agents", ["lead-1"])
                raise RuntimeError("abort tx")
        except RuntimeError:
            pass
        self.assertIsNone(collar.curtain_reason_fast(self.hub, "lead-1"))

        from switchboard import runner as _runner
        self.hub.s.set_agent("peer-1", mode="observed", pane="%77", state="idle")
        self.hub.send({"to": "peer-1", "body": "hello pane", "from": "owner"})
        lock_free_during_tmux = []
        orig_run = _runner.subprocess.run
        orig_rsleep = _runner.time.sleep

        def spy_run(argv, **kw):
            def check_from_other_thread():
                got = collar._COLLAR_LOCK.acquire(blocking=False)
                if got:
                    collar._COLLAR_LOCK.release()
                lock_free_during_tmux.append(got)
            t = threading.Thread(target=check_from_other_thread)
            t.start()
            t.join(timeout=1.0)
            return None

        _runner.subprocess.run = spy_run
        _runner.time.sleep = lambda _s: None
        try:
            self.hub.r.pane_deliver(self.hub.s.agent("peer-1"))
        finally:
            _runner.subprocess.run = orig_run
            _runner.time.sleep = orig_rsleep
        self.assertTrue(lock_free_during_tmux and all(lock_free_during_tmux),
                        f"_COLLAR_LOCK was held during tmux send-keys: {lock_free_during_tmux}")

        import switchboard.terminals as _termmod

        class _FastTerm:
            def __init__(self):
                self.writes = []
                self.alive = True
                self.last_output = 0.0
                self.last_owner_input = 0.0
                self.state = {"pid": 55556, "started_at": time.time() - 60}
            def text(self): return ""
            def view(self): return True, False, ""
            def dialog(self): return None
            def steady_for(self): return 30.0
            def write(self, data): self.writes.append(data)
            def composer_tail(self): return ""

        ft = _FastTerm()
        old_term = self.hub.t.term
        old_tsleep = _termmod.time.sleep
        sleep_lock_free = []

        def spy_tsleep(sec):
            def chk():
                got = collar._COLLAR_LOCK.acquire(blocking=False)
                if got:
                    collar._COLLAR_LOCK.release()
                sleep_lock_free.append((sec, got))
            th = threading.Thread(target=chk)
            th.start()
            th.join(timeout=1.0)

        self.hub.t.term = lambda aid: ft if aid == "lead-1" else None
        _termmod.time.sleep = spy_tsleep
        try:
            self.hub.send({"from": "owner", "to": "lead-1", "body": "nonblocking paste"})
            self.hub.t._deliver_one(self.hub.s.agent("lead-1"))
        finally:
            self.hub.t.term = old_term
            _termmod.time.sleep = old_tsleep
        self.assertEqual(len(ft.writes), 2)
        self.assertTrue(sleep_lock_free and all(ok for _, ok in sleep_lock_free),
                        f"_COLLAR_LOCK held during _deliver_one sleep: {sleep_lock_free}")


if __name__ == "__main__":
    unittest.main()
