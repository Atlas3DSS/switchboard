"""Native atlas-ingine provider + unified Atlas Omni Prompt Mode tests (zero GPUs; mock local ingine-serve).
Run: python3 -m unittest tests.test_ingine_omni
"""
import base64
import http.server
import json
import os
import queue
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbingine-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_WORKSPACE"] = os.path.join(TMP, "ws")
os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)

from switchboard import discovery, ingine, omni, transcript  # noqa: E402
from switchboard.hub import Hub, ThreadingHTTPServer, make_handler  # noqa: E402
from switchboard.store import Store, new_id, now  # noqa: E402

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7+8b8AAAAASUVORK5CYII="
)


class _MockIngineServer:
    """Mock local ingine-serve implementing atlas-omni-ipc/v1 SSE, emerging previews, media items, Ears."""

    def __init__(self):
        self.seen_headers = []
        self.seen_bodies = []
        self.slow_mode = False
        self.ears_enabled = True
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send_json(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/health":
                    return self._send_json(200, {"status": "ok", "model": "inkling-local-1", "queue_depth": 0})
                if self.path == "/v1/models":
                    return self._send_json(200, {"data": [{"id": "inkling-local-1"}, {"id": "atlas-qwen-27b"}]})
                if self.path == "/v1/personas":
                    return self._send_json(200, {"personas": [{"id": "plato-craft", "name": "Plato Craft"}]})
                return self._send_json(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n)
                parent.seen_headers.append(dict(self.headers))
                if self.path == "/v1/audio/transcriptions":
                    if not parent.ears_enabled:
                        return self._send_json(404, {"error": "ears disabled"})
                    return self._send_json(200, {"text": "paint a lantern in the rain"})
                if self.path == "/v1/chat/completions":
                    body = json.loads(raw.decode())
                    parent.seen_bodies.append(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def send_ev(line):
                        self.wfile.write((line + "\n\n").encode())
                        self.wfile.flush()

                    try:
                        send_ev(": keep-alive")
                        if parent.slow_mode:
                            for i in range(40):
                                time.sleep(0.05)
                                send_ev("data: " + json.dumps({"choices": [{"delta": {"content": f"tok{i} "}}]}))
                            send_ev("data: [DONE]")
                            return
                        # Emit emerging preview + text deltas + inline image item + usage
                        em = {
                            "emerging": {
                                "item_id": "em-1",
                                "type": "image",
                                "step": 1,
                                "of": 4,
                                "preview": "data:image/png;base64," + base64.b64encode(TINY_PNG).decode(),
                            }
                        }
                        send_ev("data: " + json.dumps(em))
                        send_ev("data: " + json.dumps({"model": "inkling-local-1", "choices": [{"delta": {"content": "Hello "}}]}))
                        send_ev("data: " + json.dumps({"choices": [{"delta": {"content": "from local!\n```python\nprint(42)\n```"}}]}))
                        send_ev("data: " + json.dumps({
                            "items": [{
                                "type": "image",
                                "media_type": "image/png",
                                "b64": base64.b64encode(TINY_PNG).decode(),
                                "caption": "Lantern render",
                                "name": "lantern.png",
                            }],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 18, "total_tokens": 30},
                        }))
                        send_ev("data: [DONE]")
                    except OSError:
                        pass
                    return
                return self._send_json(404, {"error": "not found"})

        class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.srv = ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class IngineOmniTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockIngineServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        ingine._health_cache.clear()
        self.mock.seen_headers.clear()
        self.mock.seen_bodies.clear()
        self.mock.slow_mode = False
        self.mock.ears_enabled = True
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.proj_dir = os.path.join(self.dir, "proj_alpha")
        os.makedirs(self.proj_dir, exist_ok=True)
        self.hub = Hub(Store(os.path.join(self.dir, "hub.db")))
        self.hub.s.upsert_project({"id": "switchboard", "name": "Switchboard", "cwd": self.proj_dir, "lead": "sb-lead"})
        self.hub.s.add_agent({"id": "sb-lead", "project": "switchboard", "title": "SB Lead", "provider": "claude",
                              "account": "one", "mode": "terminal", "session_id": None, "cwd": self.proj_dir, "state": "idle"})
        os.environ["ATLAS_INGINE_URL"] = self.mock.url

    def tearDown(self):
        os.environ.pop("ATLAS_INGINE_URL", None)

    def test_health_and_loopback_guard(self):
        h = ingine.health(self.hub.s, force=True)
        self.assertTrue(h["ok"], h)
        self.assertEqual(h["model"], "inkling-local-1")
        self.assertIn("inkling-local-1", [m["id"] for m in h["models"]])
        self.assertEqual(h["personas"][0]["id"], "plato-craft")

        # Loopback-only guard when ATLAS_INGINE_URL is not overriding
        os.environ.pop("ATLAS_INGINE_URL", None)
        self.hub.s.set_setting("ingine", {"url": "http://example.com:8003"})
        with self.assertRaises(ValueError):
            ingine.endpoint_url(self.hub.s)

    def test_discovery_and_create_omni_agent(self):
        self.assertIn("atlas-ingine", discovery.AGENT_CLIS)
        accts = [a for a in discovery.accounts() if a["kind"] == "atlas-ingine"]
        self.assertEqual(len(accts), 1)
        a = self.hub.create_agent({"project": "switchboard", "provider": "atlas-ingine", "title": "Local Inkling"})
        self.assertEqual(a["provider"], "atlas-ingine")
        self.assertEqual(a["mode"], "omni")
        self.assertEqual(a["account"], "atlas-ingine")
        self.assertTrue(a["session_id"])

    def test_stream_chat_and_cancel(self):
        deltas = []
        emerg = []
        res = ingine.stream_chat(
            self.mock.url, "scope-a", [{"role": "user", "content": "hi"}],
            on_delta=deltas.append, on_emerging=emerg.append,
        )
        self.assertFalse(res["cancelled"])
        self.assertIn("Hello from local!", res["text"])
        self.assertEqual(len(emerg), 1)
        self.assertEqual(emerg[0]["step"], 1)
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["usage"]["total_tokens"], 30)
        hdrs = {k.lower(): v for k, v in self.mock.seen_headers[-1].items()}
        self.assertEqual(hdrs["x-atlas-client-scope"], "switchboard:scope-a")
        self.assertEqual(hdrs["x-atlas-protocol"], "atlas-omni-ipc/v1")

        # Abort mid-stream via cancel_event
        self.mock.slow_mode = True
        ev = threading.Event()
        threading.Timer(0.12, ev.set).start()
        res2 = ingine.stream_chat(self.mock.url, "scope-cancel", [{"role": "user", "content": "slow"}], cancel_event=ev)
        self.assertTrue(res2["cancelled"])

    def test_media_storage_save_and_box_refusal(self):
        self.assertTrue(os.path.isdir(os.path.join(os.environ["SB_STATE"], "media")))
        meta = ingine.save_media(TINY_PNG, "image/png", project="switchboard", agent="omni", name="test.png")
        self.assertTrue(os.path.isfile(meta["path"]))
        self.assertEqual(ingine.media_meta(meta["id"])["bytes"], len(TINY_PNG))
        dest = ingine.save_media_to_project(meta["id"], self.proj_dir)
        self.assertTrue(os.path.isfile(dest["saved_to"]))
        self.assertIn(os.path.join("outputs", "omni"), dest["saved_to"])
        with mock.patch.dict(os.environ, {"SB_MEDIA_BLOCKED_PREFIXES": "/tmp/blocked_media"}):
            with self.assertRaises(PermissionError):
                ingine.save_media_to_project(meta["id"], "/tmp/blocked_media/never_here")

    def test_omni_bus_online_turn_ledger_and_transcript(self):
        q = self.hub.omni.subscribe("omni")
        try:
            r = self.hub.omni.submit({"scope": "omni", "text": "draw a lantern", "channel": "text"})
            self.assertTrue(r["ok"])
            events = []
            deadline = time.time() + 5.0
            while time.time() < deadline:
                try:
                    ev = q.get(timeout=0.5)
                    events.append(ev)
                    if ev["event"] == "done":
                        break
                except queue.Empty:
                    pass
            kinds = [e["event"] for e in events]
            self.assertIn("request", kinds)
            self.assertIn("emerging", kinds)
            self.assertIn("delta", kinds)
            self.assertIn("item", kinds)
            self.assertIn("done", kinds)

            item_ev = [e["data"] for e in events if e["event"] == "item"][0]
            types = [it["type"] for it in item_ev["items"]]
            self.assertEqual(types, ["text", "code", "image"])
            self.assertTrue(item_ev["items"][2]["media_id"])

            st = self.hub.omni.state("omni")
            self.assertEqual(len(st["ledger"]), 1)
            self.assertEqual(st["ledger"][0]["sequence"], 1)
            path = discovery.transcript_path("atlas-ingine", st["session_id"], "atlas-ingine")
            self.assertTrue(path and os.path.isfile(path))
            self.assertIn("Hello from local!", transcript.last_reply(path, "atlas-ingine")[0])
            self.assertEqual(discovery.last_model(path, "atlas-ingine"), "inkling-local-1")
            self.assertTrue(discovery.transcript_has_user_text(path, "atlas-ingine", "draw a lantern", time.time() - 60))
        finally:
            self.hub.omni.unsubscribe("omni", q)

    def test_voice_mode_commands_and_offline_fallback(self):
        # Voice/text mode & ledger commands
        r1 = self.hub.omni.submit({"scope": "omni", "text": "all tools"})
        self.assertEqual(r1, {"ok": True, "action": "mode", "mode": "power_user"})
        r2 = self.hub.omni.submit({"scope": "omni", "text": "show my history"})
        self.assertEqual(r2, {"ok": True, "action": "ledger", "open": True})

        # Point ingine-serve at a closed port to test Owner Decision #3 offline fallback
        os.environ["ATLAS_INGINE_URL"] = "http://127.0.0.1:1"
        ingine._health_cache.clear()

        # 1) Local media request while offline -> 1-line notice, never launches GPU
        rm = self.hub.omni.submit({"scope": "omni", "text": "generate an image of a dragon"})
        self.assertTrue(rm.get("offline_media"), rm)
        self.assertIn("offline", rm["text"].lower())

        # 2) Coding/ops prompt while offline -> silently routes to Switchboard lead and mirrors reply
        rc = self.hub.omni.submit({"scope": "omni", "text": "check why the unit tests failed"})
        self.assertEqual(rc["routed_to"], "sb-lead")
        mid = rc["message_id"]
        self.hub.s.x("UPDATE messages SET state='done', reply='All 12 tests are green now.', finished_at=? WHERE id=?",
                     (now(), mid))
        q = self.hub.omni.subscribe("omni")
        try:
            self.hub.omni.poll_watches()
            evs = []
            while not q.empty():
                evs.append(q.get_nowait())
            item_evs = [e["data"] for e in evs if e["event"] == "item"]
            self.assertEqual(len(item_evs), 1)
            self.assertEqual(item_evs[0]["agent"], "sb-lead")
            self.assertIn("All 12 tests are green", item_evs[0]["text"])
        finally:
            self.hub.omni.unsubscribe("omni", q)

    def test_needs_you_oldest_first_and_ignores_info(self):
        # Info notice should not appear in needs_you
        self.hub.notify("sb-lead", "fyi build finished", level="info", idem="i1")
        self.assertIsNone(self.hub.omni.state("omni")["needs_you"])
        # Non-blocked need ("results are in") should not appear in needs_you
        self.hub.notify("sb-lead", "results are in for review", level="need", idem="n_info")
        self.assertIsNone(self.hub.omni.state("omni")["needs_you"])
        # Two decisions -> oldest is shown first
        d1 = new_id("d")
        d2 = new_id("d")
        self.hub.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at) VALUES(?,?,?,?,?,?)",
                     (d1, "switchboard", "sb-lead", "First question?", json.dumps(["yes", "no"]), "2026-11-27T01:00:00Z"))
        self.hub.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at) VALUES(?,?,?,?,?,?)",
                     (d2, "switchboard", "sb-lead", "Second question?", json.dumps(["a", "b"]), "2026-11-27T02:00:00Z"))
        ny = self.hub.omni.state("omni")["needs_you"]
        self.assertIsNotNone(ny)
        self.assertEqual(ny["id"], d1)
        self.assertEqual(ny["waiting_count"], 2)

    def test_http_routes_and_media_range(self):
        from switchboard import barrier, hub as hub_mod
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        port = srv.server_address[1]
        host_entry = f"127.0.0.1:{port}"
        hub_mod.ALLOWED_HOSTS.add(host_entry)
        orig_ident = barrier.identify
        barrier.identify = lambda *_a, **_kw: barrier.Caller(None, None, False, True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://{host_entry}"
            # GET /api/omni/health
            with urllib.request.urlopen(base + "/api/omni/health", timeout=3) as r:
                h = json.loads(r.read().decode())
                self.assertTrue(h["ok"])
            # POST /api/omni/upload (image/png, CSRF-safe)
            req = urllib.request.Request(
                base + "/api/omni/upload",
                data=TINY_PNG,
                method="POST",
                headers={"Content-Type": "image/png", "X-Filename": "dot.png", "X-Media-Type": "image/png"},
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                up = json.loads(r.read().decode())
                self.assertTrue(up["id"].startswith("med-"))
            # GET /api/media/<id> with Range header -> 206 Partial Content
            rreq = urllib.request.Request(base + up["url"], headers={"Range": "bytes=0-7"})
            with urllib.request.urlopen(rreq, timeout=3) as r:
                self.assertEqual(r.status, 206)
                chunk = r.read()
                self.assertEqual(chunk, TINY_PNG[:8])
                self.assertTrue(r.headers.get("Content-Range", "").startswith("bytes 0-7/"))
            # POST /api/omni/transcribe -> Ears text
            treq = urllib.request.Request(
                base + "/api/omni/transcribe",
                data=b"RIFF0000WAVE",
                method="POST",
                headers={"Content-Type": "audio/wav", "X-Filename": "v.wav"},
            )
            with urllib.request.urlopen(treq, timeout=3) as r:
                tr = json.loads(r.read().decode())
                self.assertEqual(tr["text"], "paint a lantern in the rain")
        finally:
            barrier.identify = orig_ident
            hub_mod.ALLOWED_HOSTS.discard(host_entry)
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
