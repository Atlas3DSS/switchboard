"""Unit tests for DEC 2026 synchronized output framing, clean_tail(), and Term.redraw()."""
import json
import time
import unittest

from switchboard import terminals
from switchboard.terminals import (
    CLEAR_SCREEN,
    SYNC_BEGIN,
    SYNC_END,
    BrowserStreamFilter,
    Term,
    balance_sync,
    clean_tail,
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


if __name__ == "__main__":
    unittest.main()
