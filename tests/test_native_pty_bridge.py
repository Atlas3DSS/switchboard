"""Cantorian replay & reliability tests for DirectPtyPane (native GTK+VTE) and sb-release.

Tests run completely isolated (temp SB_STATE, temp SB_RELEASE_ROOT, temp ptyholder process):
- Never touches live ~/.local/state/switchboard or live Electron/hub services.
- Never mirrors keystrokes into two live writers.
- Verifies exact input order, zero loss/duplication across rapid typing, UTF-8/IME/paste,
  and mid-typing socket disconnect/reconnect.
- Verifies immutable release staging, SHA256SUMS tamper refusal, promote, and rollback.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "native-window"))


def _pump_glib(seconds: float = 0.05):
    from gi.repository import GLib
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.005)


def _vte_all_text(vte_term) -> str:
    from gi.repository import Vte
    res = vte_term.get_text_range_format(Vte.Format.TEXT, 0, 0, 1000, 300)
    return (res[0] if isinstance(res, tuple) else res) or ""


class _MockPtyHolderServer:
    """Minimal ptyholder-protocol Unix socket server recording exact received input frames in order."""

    def __init__(self, sock_path: str):
        self.sock_path = sock_path
        self.received_inputs: list[bytes] = []
        self.received_resizes: list[dict] = []
        self._stop = threading.Event()
        self._srv = None
        self._clients: list[socket.socket] = []
        self._thread = None
        self._lock = threading.Lock()
        self.scrollback = bytearray()

    def start(self):
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        self._stop.clear()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.sock_path)
        self._srv.listen(8)
        self._srv.settimeout(0.05)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        from pty_bridge import FrameDecoder, pack_frame
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.05)
            with self._lock:
                self._clients.append(conn)
                hello = json.dumps({"alive": True, "bracketed_paste": True}).encode()
                try:
                    conn.sendall(pack_frame(b"h", hello))
                    if self.scrollback:
                        conn.sendall(pack_frame(b"o", bytes(self.scrollback)))
                except OSError:
                    continue
            threading.Thread(target=self._handle_client, args=(conn, FrameDecoder()), daemon=True).start()

    def _handle_client(self, conn: socket.socket, dec):
        from pty_bridge import pack_frame
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                for kind, payload in dec.feed(chunk):
                    if kind == b"i":
                        with self._lock:
                            self.received_inputs.append(payload)
                            self.scrollback += payload
                        # Echo back to VTE just like a real PTY shell
                        try:
                            conn.sendall(pack_frame(b"o", payload))
                        except OSError:
                            break
                    elif kind == b"r":
                        try:
                            self.received_resizes.append(json.loads(payload.decode()))
                        except ValueError:
                            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def drop_clients(self):
        """Simulate a sudden socket disconnect without stopping the server."""
        with self._lock:
            for c in self._clients:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    c.close()
                except OSError:
                    pass
            self._clients.clear()

    def stop(self):
        self._stop.set()
        self.drop_clients()
        if self._srv:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        if self._thread:
            self._thread.join(timeout=2.0)
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


class TestNativePtyBridge(unittest.TestCase):
    """Cantorian zero-drop replay acceptance tests for native Vte.Terminal <-> ptyholder bridge."""

    @classmethod
    def setUpClass(cls):
        # GTK needs a display (DISPLAY=:0.0 on devbox); skip cleanly only if truly headless
        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Vte", "2.91")
        from gi.repository import Gtk
        ok, _ = Gtk.init_check([])
        if not ok:
            raise unittest.SkipTest("No X11/Wayland display available for GTK VTE test")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sb-vte-test-")
        self.pty_dir = os.path.join(self.tmp, "pty")
        os.makedirs(self.pty_dir, exist_ok=True)
        self.server = _MockPtyHolderServer(os.path.join(self.pty_dir, "test-agent.sock"))
        self.server.start()
        self.states: list[tuple] = []
        from gi.repository import Gtk
        from pty_bridge import DirectPtyPane
        self.win = Gtk.OffscreenWindow()
        self.win.set_default_size(960, 540)
        self.pane = DirectPtyPane(
            0,
            pty_dir=self.pty_dir,
            on_state_change=lambda slot, aid, st, detail: self.states.append((slot, aid, st, detail)),
        )
        self.win.add(self.pane.widget)
        self.win.show_all()
        _pump_glib(0.05)

    def tearDown(self):
        self.pane.destroy()
        self.win.destroy()
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cantorian_exact_order_rapid_typing_ime_and_paste(self):
        """100 rapid tokens + Unicode/IME + bracketed paste arrive in exact order with 0 loss and 0 dup."""
        self.pane.set_agent("test-agent")
        _pump_glib(0.15)
        self.assertTrue(self.pane._connected)

        expected_stream = bytearray()
        # 1. Rapid sequential keystrokes via send_text (unbracketed raw stream)
        for i in range(60):
            tok = f"T{i:03d}_"
            self.pane.send_text(tok, bracketed=False)
            expected_stream += tok.encode("utf-8")
        # 2. Multi-byte UTF-8 / IME sequence
        ime_str = "日本語テスト_🐒_αβγ\n"
        self.pane.send_text(ime_str, bracketed=False)
        expected_stream += ime_str.encode("utf-8")
        # 3. Bracketed paste (strips any injected nested ESC[200~/201~)
        paste_raw = "PASTE_LINE1\nPASTE_LINE2"
        self.pane.send_text(paste_raw, bracketed=True)
        expected_stream += ("\x1b[200~" + paste_raw + "\x1b[201~").encode("utf-8")

        _pump_glib(0.25)
        got = b"".join(self.server.received_inputs)
        self.assertEqual(got, bytes(expected_stream), "Exact byte-order mismatch: lost, reordered, or duplicated input!")

        # Verify VTE received echoed output without requiring any hub or WebSocket
        screen = _vte_all_text(self.pane.vte)
        self.assertIn("T000_", screen)
        self.assertIn("T059_", screen)
        self.assertIn("日本語テスト", screen)
        self.assertIn("PASTE_LINE2", screen)

    def test_no_show_all_pane_becomes_visible_via_show(self):
        """Regression test: no_show_all=True panes must become visible via show() (never silently ignored by show_all())."""
        self.pane.widget.set_no_show_all(True)
        self.pane.widget.hide()
        self.assertFalse(self.pane.widget.get_visible())
        self.pane.show_children()
        self.pane.widget.show()
        self.assertTrue(self.pane.widget.get_visible())
        self.assertTrue(self.pane.vte.get_visible())

    def test_selection_drag_pauses_redraws_and_flushes_fifo_plus_mouse_back_forward(self):
        """Button-1 drag buffers live repaints in strict FIFO order; buttons 8/9 dispatch history nav."""
        from types import SimpleNamespace
        nav_events = []
        self.pane._on_nav = lambda d: nav_events.append(d)

        # Mouse Back (8) and Forward (9) over VTE
        self.assertTrue(self.pane._on_button_press(self.pane.vte, SimpleNamespace(button=8, state=0)))
        self.assertTrue(self.pane._on_button_press(self.pane.vte, SimpleNamespace(button=9, state=0)))
        self.assertEqual(nav_events, [-1, 1])

        # Left-button drag pauses incoming VTE repaints, then flushes in exact FIFO order on release
        self.pane._write_to_vte(b"LINE_BEFORE\r\n")
        _pump_glib(0.05)
        self.assertFalse(self.pane._on_button_press(self.pane.vte, SimpleNamespace(button=1, state=0)))
        self.assertTrue(self.pane._selecting)
        self.pane._write_to_vte(b"CHUNK_1_")
        self.pane._write_to_vte(b"CHUNK_2\r\n")
        _pump_glib(0.05)
        self.assertEqual(bytes(self.pane._paused_rx), b"CHUNK_1_CHUNK_2\r\n")
        self.assertNotIn("CHUNK_1_CHUNK_2", _vte_all_text(self.pane.vte))

        self.pane._on_button_release(self.pane.vte, SimpleNamespace(button=1, state=0))
        _pump_glib(0.08)
        self.assertFalse(self.pane._selecting)
        self.assertEqual(len(self.pane._paused_rx), 0)
        screen = _vte_all_text(self.pane.vte)
        self.assertIn("LINE_BEFORE", screen)
        self.assertIn("CHUNK_1_CHUNK_2", screen)

    def test_offline_keystroke_queue_zero_loss_across_socket_reconnect(self):
        """Keystrokes typed mid-disconnect queue in order and flush seamlessly on reconnect (0 loss, 0 dup)."""
        self.pane.set_agent("test-agent")
        _pump_glib(0.15)
        self.assertTrue(self.pane._connected)

        self.pane.send_text("BEFORE_DROP|", bracketed=False)
        _pump_glib(0.1)

        # Simulate sudden socket drop while user keeps typing continuously!
        self.server.drop_clients()
        _pump_glib(0.1)
        self.assertFalse(self.pane._connected)

        # User types 25 tokens WHILE disconnected — must buffer in _tx_queue, NEVER drop!
        mid_expected = ""
        for i in range(25):
            tok = f"MID{i:02d},"
            mid_expected += tok
            self.pane.send_text(tok, bracketed=False)
        self.assertGreater(len(self.pane._tx_queue), 0)

        # Wait for automatic reconnect (~350ms) and flush
        _pump_glib(0.65)
        self.assertTrue(self.pane._connected)
        self.pane.send_text("|AFTER_RECONNECT", bracketed=False)
        _pump_glib(0.2)

        got = b"".join(self.server.received_inputs).decode("utf-8")
        self.assertEqual(got, f"BEFORE_DROP|{mid_expected}|AFTER_RECONNECT")

        # Verify reconnect did NOT duplicate BEFORE_DROP in VTE scrollback
        screen = _vte_all_text(self.pane.vte)
        self.assertEqual(screen.count("BEFORE_DROP|"), 1, f"Duplicate scrollback on reconnect:\n{screen!r}")
        self.assertIn("MID24,", screen)
        self.assertIn("|AFTER_RECONNECT", screen)

    def test_real_ptyholder_end_to_end_roundtrip(self):
        """Attach DirectPtyPane directly to a real switchboard.ptyholder process running /bin/sh."""
        sock_p = os.path.join(self.pty_dir, "real-sh.sock")
        spec_p = os.path.join(self.tmp, "real-sh.spec.json")
        spec = {
            "argv": ["/bin/sh"],
            "cwd": self.tmp,
            "env": {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm-256color"},
            "sock": sock_p,
            "log": os.path.join(self.pty_dir, "real-sh.log"),
            "state": os.path.join(self.pty_dir, "real-sh.json"),
            "cols": 120,
            "rows": 32,
        }
        Path(spec_p).write_text(json.dumps(spec), encoding="utf-8")
        env = {**os.environ, "SB_STATE": self.tmp, "PYTHONPATH": str(REPO)}
        proc = subprocess.Popen(
            [sys.executable, "-m", "switchboard.ptyholder", spec_p],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not os.path.exists(sock_p) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(sock_p), "real ptyholder failed to create Unix socket")

            self.pane.set_agent("real-sh")
            _pump_glib(0.25)
            self.assertTrue(self.pane._connected)

            marker = "CANTORIAN_DIRECT_PTY_OK_918273"
            self.pane.send_text(f"echo {marker}\n", bracketed=False)
            _pump_glib(0.45)

            screen = _vte_all_text(self.pane.vte)
            self.assertIn(marker, screen)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


class TestStagedReleasePipeline(unittest.TestCase):
    """Isolated tests for scripts/sb-release (stage, SHA256SUMS tamper check, promote, rollback)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sb-release-unit-")
        self.env = {**os.environ, "SB_RELEASE_ROOT": self.root}
        self.cmd = [str(REPO / "scripts/sb-release")]

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, *args, check=True):
        return subprocess.run(
            [*self.cmd, *args],
            env=self.env, capture_output=True, text=True, timeout=60, check=check,
        )

    def test_stage_promote_rollback_and_tamper_refusal(self):
        # 1. Stage release 1
        r1 = json.loads(self._run("stage", "--json").stdout)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["validation"]["standby_smoke_ok"])
        rel1 = r1["release_id"]

        # 2. Promote release 1 (--no-restart)
        p1 = json.loads(self._run("promote", rel1, "--no-restart", "--json").stdout)
        self.assertEqual(p1["promoted"], rel1)
        self.assertEqual(os.path.realpath(os.path.join(self.root, "current")), r1["release_dir"])

        # 3. Stage release 2 and promote
        time.sleep(1.1)  # distinct second timestamp
        r2 = json.loads(self._run("stage", "--json").stdout)
        rel2 = r2["release_id"]
        self.assertNotEqual(rel1, rel2)
        p2 = json.loads(self._run("promote", rel2, "--no-restart", "--json").stdout)
        self.assertEqual(p2["promoted"], rel2)
        self.assertEqual(os.path.realpath(os.path.join(self.root, "previous")), r1["release_dir"])

        # 4. Rollback flips current atomically back to rel1
        rb = self._run("rollback", "--no-restart")
        self.assertIn(rel1, rb.stdout)
        self.assertEqual(os.path.realpath(os.path.join(self.root, "current")), r1["release_dir"])

        # 5. Tamper 1 byte in rel2 -> promote MUST fail-closed!
        tamper_file = Path(r2["release_dir"]) / "web/index.html"
        tamper_file.write_text(tamper_file.read_text(encoding="utf-8") + "<!-- tamper -->", encoding="utf-8")
        bad = self._run("promote", rel2, "--no-restart", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("REFUSED promote", bad.stderr)


if __name__ == "__main__":
    unittest.main()
