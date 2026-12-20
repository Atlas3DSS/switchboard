"""Unit tests for DEC 2026 synchronized output framing, clean_tail(), and Term.redraw()."""
import json
import time
import unittest

from switchboard import ptyholder, terminals
from switchboard.terminals import (
    BRACKETED_PASTE_OFF,
    BRACKETED_PASTE_ON,
    CLEAR_SCREEN,
    SYNC_BEGIN,
    SYNC_END,
    BrowserStreamFilter,
    Term,
    atomic_replay,
    balance_sync,
    bracketed_paste_state,
    clean_tail,
    inject_bracketed_paste,
)


def _is_unbalanced_sync(frame):
    last_h = frame.rfind(SYNC_BEGIN)
    if last_h < 0:
        return False
    return last_h > frame.rfind(SYNC_END)


class RedrawTests(unittest.TestCase):
    def test_balance_sync(self):
        self.assertEqual(balance_sync(b"plain text"), b"plain text")
        self.assertEqual(balance_sync(SYNC_BEGIN + b"ok" + SYNC_END), SYNC_BEGIN + b"ok" + SYNC_END)
        self.assertEqual(balance_sync(SYNC_BEGIN + b"cut"), SYNC_BEGIN + b"cut" + SYNC_END)
        self.assertEqual(
            balance_sync(SYNC_BEGIN + b"a" + SYNC_END + SYNC_BEGIN + b"b"),
            SYNC_BEGIN + b"a" + SYNC_END + SYNC_BEGIN + b"b" + SYNC_END,
        )

    def test_clean_tail_snaps_to_dec2026_boundary(self):
        tick = SYNC_BEGIN + b"\n\n\n\x1b[94C\x1b[90m2s\x1b[m\x1b[3A\x1b[96D" + SYNC_END
        stream = b"prefix" * 100 + tick * 20
        # Slice deliberately mid-frame inside a tick
        cut_len = len(tick) * 5 + 10
        out = clean_tail(stream, cut_len)
        self.assertTrue(out.startswith(SYNC_BEGIN), f"expected clean frame start, got {out[:40]!r}")
        self.assertFalse(_is_unbalanced_sync(out))

    def test_clean_tail_keeps_giant_repaint_before_distant_spinner(self):
        repaint = b"line\n" * 4000  # 20 KB of plain lines before first SYNC_BEGIN
        spinner = SYNC_BEGIN + b"spin" + SYNC_END
        stream = b"old" * 1000 + repaint + spinner
        out = clean_tail(stream, 18000)
        # Should snap to the first newline rather than skipping 18 KB forward to spinner
        self.assertGreater(len(out), 15000)
        self.assertTrue(out.startswith(b"line\n"))

    def test_timeout_flush_never_emits_unbalanced_sync(self):
        f = BrowserStreamFilter(hold_max_s=0.45)
        frames, wait_s = f.feed(SYNC_BEGIN + b"partial update", now=1.0)
        self.assertEqual(frames, [])
        self.assertIsNotNone(wait_s)
        frames, wait_s = f.poll(now=1.5)
        self.assertEqual(len(frames), 1)
        self.assertFalse(_is_unbalanced_sync(frames[0]))
        self.assertTrue(frames[0].endswith(SYNC_END))

    def test_partial_prefix_emits_completed_frames_immediately(self):
        f = BrowserStreamFilter(hold_max_s=0.45)
        f1 = SYNC_BEGIN + b"frame1" + SYNC_END
        f2 = SYNC_BEGIN + b"frame2" + SYNC_END
        f3_a = SYNC_BEGIN + b"frame3-part1"
        f3_b = b"-part2" + SYNC_END
        frames, wait_s = f.feed(f1 + f2 + f3_a, now=10.0)
        self.assertEqual(frames, [f1 + f2])
        self.assertIsNotNone(wait_s)
        self.assertFalse(_is_unbalanced_sync(frames[0]))
        frames2, wait_s2 = f.feed(f3_b, now=10.01)
        self.assertEqual(frames2, [f3_a + f3_b])
        self.assertIsNone(wait_s2)

    def test_chunk_split_escape_marker_caught(self):
        f = BrowserStreamFilter(hold_max_s=0.45)
        # Split \x1b[?2026h right across chunk boundaries: "\x1b[?20" + "26h..."
        frames1, wait1 = f.feed(b"hello\x1b[?20", now=1.0)
        self.assertEqual(frames1, [b"hello"])
        self.assertIsNotNone(wait1)
        frames2, wait2 = f.feed(b"26hinside", now=1.01)
        self.assertEqual(frames2, [])
        self.assertIsNotNone(wait2)
        # Split \x1b[?2026l across chunks too
        frames3, wait3 = f.feed(b"\x1b[?202", now=1.02)
        self.assertEqual(frames3, [])
        frames4, wait4 = f.feed(b"6l", now=1.03)
        self.assertEqual(frames4, [SYNC_BEGIN + b"inside" + SYNC_END])
        self.assertIsNone(wait4)

    def test_lone_escape_flushes_after_carry_hold(self):
        f = BrowserStreamFilter()
        frames, wait_s = f.feed(b"abc\x1b", now=2.0)
        self.assertEqual(frames, [b"abc"])
        self.assertIsNotNone(wait_s)
        frames2, wait_s2 = f.poll(now=2.1)
        self.assertEqual(frames2, [b"\x1b"])
        self.assertIsNone(wait_s2)

    def test_agy_tick_stream_zero_unbalanced_across_chunk_sizes(self):
        tick = SYNC_BEGIN + b"\n\n\n\x1b[94C\x1b[90m12s\x1b[m\x1b[3A\x1b[96D" + SYNC_END
        stream = tick * 300
        for step in (7, 19, 64, 512, 4096, 65536):
            f = BrowserStreamFilter()
            emitted = []
            t = 100.0
            for i in range(0, len(stream), step):
                frames, _ = f.feed(stream[i:i + step], now=t)
                emitted.extend(frames)
                t += 0.01
            emitted.extend(f.flush())
            unbalanced = sum(1 for fr in emitted if _is_unbalanced_sync(fr))
            self.assertEqual(unbalanced, 0, f"step={step} produced {unbalanced} unbalanced frames")

    def test_term_redraw_bounces_rows_and_restores(self):
        term = Term("test-agent", {})
        sent = []
        term.send = lambda kind, payload: sent.append((kind, json.loads(payload.decode())))
        term.resize(180, 50)
        sent.clear()
        term.redraw(180, 50)
        deadline = time.time() + 1.0
        while len(sent) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(sent, [(b"r", {"cols": 180, "rows": 49}), (b"r", {"cols": 180, "rows": 50})])
        self.assertEqual(term.size, (180, 50))

    def test_term_redraw_does_not_clobber_newer_resize(self):
        term = Term("test-agent", {})
        sent = []
        term.send = lambda kind, payload: sent.append((kind, json.loads(payload.decode())))
        term.resize(180, 50)
        sent.clear()
        term.redraw(180, 50)
        # Immediately resize to a new size before the 50ms restore fires
        term.resize(100, 30)
        time.sleep(0.1)
        self.assertEqual(term.size, (100, 30))
        self.assertEqual(sent[-1], (b"r", {"cols": 100, "rows": 30}))

    def test_bracketed_paste_preserved_across_truncation_and_sync(self):
        big = BRACKETED_PASTE_ON + (b"line of output\n" * 20000)
        self.assertIs(bracketed_paste_state(big), True)
        # Tail alone loses the startup ?2004h, but atomic_replay re-emits it inside SYNC_END.
        tail_only = clean_tail(big, 4096)
        self.assertIsNone(bracketed_paste_state(tail_only))
        replayed = atomic_replay(big, max_bytes=4096)
        self.assertTrue(replayed.endswith(SYNC_END))
        self.assertFalse(_is_unbalanced_sync(replayed))
        self.assertIs(bracketed_paste_state(replayed), True)
        # Explicit False overrides and keeps SYNC_END trailing.
        off = inject_bracketed_paste(SYNC_BEGIN + b"hi" + BRACKETED_PASTE_ON + SYNC_END, False)
        self.assertTrue(off.endswith(SYNC_END))
        self.assertIs(bracketed_paste_state(off), False)

    def test_stream_filter_preserves_bracketed_paste_on_trimmed_burst(self):
        f = BrowserStreamFilter(trim_max=8192, hold_max_s=0.45)
        huge = SYNC_BEGIN + BRACKETED_PASTE_ON + (b"line of output\n" * 1500) + SYNC_END
        frames, _ = f.feed(huge, now=1.0)
        self.assertEqual(len(frames), 1)
        self.assertTrue(frames[0].endswith(SYNC_END))
        self.assertIs(bracketed_paste_state(frames[0]), True)

    def test_term_and_ptyholder_track_split_bracketed_paste_and_defaults(self):
        st, carry = ptyholder.scan_bracketed_paste(b"abc\x1b[?20")
        self.assertIsNone(st)
        st, carry = ptyholder.scan_bracketed_paste(b"04hxyz", carry, st)
        self.assertIs(st, True)
        st, carry = ptyholder.scan_bracketed_paste(b"\x1b[?2004l", carry, st)
        self.assertIs(st, False)

        # Detached agent whose 2MB log rotated past startup ?2004h still defaults True for agent CLIs.
        t_agy = Term("a1", {})
        t_agy.provider = "antigravity"
        t_agy.update_bracketed_paste(b"plain rotated output", is_initial=True)
        self.assertIs(t_agy.bracketed_paste, True)
        t_agy.update_bracketed_paste(b"\x1b[?2004l")
        self.assertIs(t_agy.bracketed_paste, False)
        t_agy.update_bracketed_paste(b"\x1b[?20")
        t_agy.update_bracketed_paste(b"04h")
        self.assertIs(t_agy.bracketed_paste, True)

        # Shell with no ?2004h marker does not force-enable bracketed paste.
        t_sh = Term("sh1", {})
        t_sh.provider = "shell"
        t_sh.update_bracketed_paste(b"plain output", is_initial=True)
        self.assertIsNone(t_sh.bracketed_paste)

    def test_unfocused_ws_pauses_live_frames_and_resyncs_atomically_on_focus(self):
        import os, queue, tempfile, threading
        from switchboard import ws as wsmod
        from switchboard.hub import Hub
        from switchboard.store import Store

        class FakeWS:
            def __init__(self):
                self.closed = False
                self.sending_since = 0.0
                self.sent = []
                self._rx = queue.Queue()
            def send(self, data):
                self.sent.append(data)
            def recv(self):
                item = self._rx.get(timeout=5.0)
                if item is None:
                    raise ConnectionError("closed")
                return item
            def push_text(self, obj):
                self._rx.put((wsmod.TEXT, json.dumps(obj).encode()))
            def close(self):
                self.closed = True
                self._rx.put(None)
            def abort(self):
                self.close()

        tmp = tempfile.mkdtemp(prefix="sbvis-")
        h = Hub(Store(os.path.join(tmp, "hub.db")))
        h.s.upsert_project({"id": "p", "name": "P"})
        h.s.add_agent({"id": "a1", "project": "p", "title": "a1", "provider": "antigravity", "account": "x",
                       "mode": "terminal", "session_id": None, "cwd": tmp, "state": "idle"})
        t = Term("a1", {"pid": 123, "started_at": time.time()})
        t.provider = "antigravity"
        t.buf.extend(b"initial screen\r\n")
        h.t.terms["a1"] = t
        sock = FakeWS()
        th = threading.Thread(target=h.terminal_session, args=(sock, h.s.agent("a1"), False), daemon=True)
        th.start()
        deadline = time.time() + 3.0
        while len(sock.sent) < 2 and time.time() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(len(sock.sent), 2)

        sock.push_text({"t": "vis", "active": False})
        time.sleep(0.05)
        n_before = len(sock.sent)
        for i in range(20):
            chunk = f"spinner tick {i}\r\n".encode()
            with t.lock:
                t.buf.extend(chunk)
                listeners = list(t.listeners)
            for fn in listeners:
                fn("o", chunk)
        time.sleep(0.15)
        self.assertEqual(len(sock.sent), n_before, "unfocused WS must not push live terminal frames")

        sock.push_text({"t": "vis", "active": True})
        deadline = time.time() + 3.0
        while len(sock.sent) < n_before + 3 and time.time() < deadline:
            time.sleep(0.02)
        new_frames = sock.sent[n_before:]
        self.assertTrue(any(isinstance(x, str) and '"resync_atomic"' in x for x in new_frames), new_frames)
        self.assertTrue(any(isinstance(x, bytes) and b"spinner tick 19" in x for x in new_frames), new_frames)
        sock.close()
        th.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
