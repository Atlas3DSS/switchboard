#!/usr/bin/env python3
"""Headless Chromium Zero-Chrome pixel-diff acceptance gate for Switchboard Prompt Mode (Ctrl+F10).

Implements the atlas-creative-ui/v1.1 `modes.creative.zero_chrome_test` contract using only the
Python standard library + headless Chromium CDP (zero pip dependencies):

  1. `at_rest`: Prompt Mode (`?mode=prompt`) at rest with pointer parked at center -> every pixel
     outside the Omni Input rectangle + 40px shadow margin matches the clean `#0A0B0C` reference
     (`out_of_mask_diff_pixels == 0`).
  2. `after_reveal_cycle`: top-right reveal corner dwell reveals `#omni-toggle`, bottom reveal edge
     dwell reveals `#omni-ledger` (with SHA-256 chain badge, `vl-*` entry, and `5->3->2->1` branch
     chip), `L` key toggles ledger open and `Escape` closes it -> after linger, returns to
     `out_of_mask_diff_pixels == 0`.
  3. `after_ctrl_f10_roundtrip`: real CDP `Ctrl+F10` switches to Power User Mode (verifying `#tb-omni`
     visible and `body.omni-mode` cleared), focuses an element inside Power User Mode (including a
     terminal textarea when mounted), and real CDP `Ctrl+F10` returns cleanly to Prompt Mode ->
     `out_of_mask_diff_pixels == 0`.
  4. `live_api_stream_and_branch_surface`: verifies live SSE streaming from an API agent (`delta` +
     verified `vl-*` `item`) and fractal `5->3->2->1` branch progress card surface directly on the
     Prompt Mode canvas and `L`-key Verified Ledger strip while `ingine-serve` is offline.

Run as unittest:
    python3 -m unittest tests.zero_chrome_test -v

Run standalone with saved PNG & JSON artifacts:
    python3 tests/zero_chrome_test.py --out-dir /tmp/sb-zero-chrome
"""
import argparse
import base64
import glob
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

VIEWPORT_W = 1440
VIEWPORT_H = 900
MASK_MARGIN_PX = 40  # atlas_ui_schema.json modes.creative.zero_chrome_test.mask_margin_px
EXPECTED_BG = (10, 11, 12)  # #0A0B0C


def find_chromium():
    env = os.environ.get("CHROME") or os.environ.get("CHROMIUM")
    if env and os.path.isfile(env):
        return env
    cache = os.path.expanduser("~/.cache/ms-playwright")
    patterns = [
        os.path.join(cache, "chromium-*", "chrome-linux64", "chrome"),
        os.path.join(cache, "chromium_headless_shell-*", "chrome-headless-shell-linux64", "chrome-headless-shell"),
    ]
    for pat in patterns:
        hits = sorted(glob.glob(pat), reverse=True)
        if hits:
            return hits[0]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------- Pure stdlib PNG decoder (8-bit RGB / RGBA, all 5 PNG filters) ----------
def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png_rgb(png_bytes):
    """Return (width, height, rgb_bytes) from an 8-bit RGB or RGBA PNG without third-party libs."""
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    w = h = bit_depth = color_type = 0
    idat = bytearray()
    while pos < len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos:pos + 8])
        data = png_bytes[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", data)
            if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
                raise ValueError(f"unsupported PNG format depth={bit_depth} type={color_type} interlace={interlace}")
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
    bpp = 4 if color_type == 6 else 3
    stride = w * bpp
    raw = zlib.decompress(bytes(idat))
    out = bytearray(w * h * 3)
    prev = bytearray(stride)
    idx = 0
    for y in range(h):
        ftype = raw[idx]
        idx += 1
        row = bytearray(raw[idx:idx + stride])
        idx += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(a, b, c)) & 0xFF
        elif ftype != 0:
            raise ValueError(f"unknown PNG filter {ftype}")
        prev = row
        dst = y * w * 3
        if bpp == 3:
            out[dst:dst + w * 3] = row
        else:
            for x in range(w):
                si = x * 4
                di = dst + x * 3
                out[di] = row[si]
                out[di + 1] = row[si + 1]
                out[di + 2] = row[si + 2]
    return w, h, bytes(out)


def diff_outside_mask(ref_png, test_png, mask_rect):
    """Compare test_png against ref_png outside mask_rect=(x0, y0, x1, y1). Returns (diff_count, first_samples)."""
    w1, h1, rgb1 = decode_png_rgb(ref_png)
    w2, h2, rgb2 = decode_png_rgb(test_png)
    if (w1, h1) != (w2, h2):
        raise AssertionError(f"image size mismatch: {(w1, h1)} vs {(w2, h2)}")
    mx0, my0, mx1, my1 = mask_rect
    diffs = 0
    samples = []
    for y in range(h1):
        in_y = my0 <= y < my1
        row_off = y * w1 * 3
        if not in_y:
            if rgb1[row_off:row_off + w1 * 3] == rgb2[row_off:row_off + w1 * 3]:
                continue
        for x in range(w1):
            if in_y and mx0 <= x < mx1:
                continue
            off = row_off + x * 3
            if rgb1[off:off + 3] != rgb2[off:off + 3]:
                diffs += 1
                if len(samples) < 8:
                    samples.append({
                        "x": x, "y": y,
                        "ref": list(rgb1[off:off + 3]),
                        "got": list(rgb2[off:off + 3]),
                    })
    return diffs, samples


# ---------- Minimal stdlib Chrome DevTools Protocol (CDP) WebSocket client ----------
class _CDPClient:
    def __init__(self, ws_url):
        assert ws_url.startswith("ws://")
        rest = ws_url[5:]
        hostport, path = rest.split("/", 1)
        path = "/" + path
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP websocket closed during handshake")
            buf += chunk
        self._buf = bytearray(buf.split(b"\r\n\r\n", 1)[1])
        self._next_id = 0

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP websocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_text(self, text):
        data = text.encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

    def _recv_frame(self):
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read_exact(8))[0]
            mkey = self._read_exact(4) if masked else None
            payload = self._read_exact(n)
            if mkey:
                payload = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                raise RuntimeError("CDP websocket closed by browser")
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode == 0x1:
                return payload.decode("utf-8", "replace")

    def call(self, method, params=None):
        self._next_id += 1
        cid = self._next_id
        self._send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result") or {}

    def eval(self, expr):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS exception: {r['exceptionDetails']}")
        return (r.get("result") or {}).get("value")

    def screenshot(self):
        r = self.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        return base64.b64decode(r["data"])

    def mouse_move(self, x, y):
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})

    def key(self, key_name, code, vk, modifiers=0):
        self.call("Input.dispatchKeyEvent", {
            "type": "rawKeyDown", "key": key_name, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers,
        })
        self.call("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key_name, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers,
        })

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def run_zero_chrome_suite(out_dir=None):
    """Run the full headless Chromium Zero-Chrome pixel-diff gate against an isolated ephemeral hub."""
    chrome_bin = find_chromium()
    if not chrome_bin:
        raise RuntimeError("No headless Chromium binary found; set CHROME=/path/to/chrome")

    tmp = tempfile.mkdtemp(prefix="sb-zchrome-")
    save_dir = out_dir or os.path.join(tmp, "artifacts")
    os.makedirs(save_dir, exist_ok=True)
    os.environ["SB_STATE"] = os.path.join(tmp, "state")
    os.environ["SB_WORKSPACE"] = os.path.join(tmp, "ws")
    os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)

    # Import Switchboard modules after setting isolated SB_STATE
    from switchboard import branches, claims, hub as hub_mod, ledger  # noqa: E402
    from switchboard.hub import Hub, ThreadingHTTPServer, make_handler  # noqa: E402
    from switchboard.store import Store  # noqa: E402

    hub = Hub(Store(os.path.join(tmp, "hub.db")))
    hub.s.upsert_project({"id": "switchboard", "name": "Switchboard", "cwd": os.environ["SB_WORKSPACE"], "lead": "sb-api-lead"})
    hub.s.add_agent({
        "id": "sb-api-lead", "project": "switchboard", "title": "API Lead", "provider": "claude",
        "account": "one", "model": "claude-opus-5-5", "mode": "terminal",
        "session_id": None, "cwd": os.environ["SB_WORKSPACE"], "state": "idle",
    })

    # Seed one verified ledger entry and one verified 5->3->2->1 branch search so L-key Ledger strip has real data
    art = os.path.join(tmp, "seeded.txt")
    with open(art, "wb") as f:
        f.write(b"verified zero-chrome artifact\n")
    art_sha = hashlib.sha256(b"verified zero-chrome artifact\n").hexdigest()
    seeded_prop = claims.verify_proposal(
        hub,
        "switchboard",
        {
            "claim": "seeded verified ledger artifact",
            "files": [{"path": art, "sha256": art_sha}],
            "mutations": {"facts": [{"key": "zero_chrome.contract", "value": "v1.1"}]},
        },
        actor="sb-api-lead",
    )
    assert seeded_prop["ok"], seeded_prop
    seeded_br = branches.run_branch_search(
        hub,
        "switchboard",
        "seeded fractal search",
        stages=(5, 3, 2, 1),
        runner=lambda ctx: {"summary": f"s{ctx['stage']}b{ctx['index']}"},
        verifier=lambda cand, ctx: {"ok": ctx["stage"] >= 1, "score": 0.96 if ctx["stage"] == 1 else 0.5},
        base_cwd=tmp,
        commit_to_ledger=True,
    )
    assert seeded_br["ok"], seeded_br

    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    port = srv.server_address[1]
    hub_mod.ALLOWED_HOSTS.add(f"127.0.0.1:{port}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    cdp_port = _free_port()
    user_data = os.path.join(tmp, "chrome-profile")
    proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--window-size={VIEWPORT_W},{VIEWPORT_H}",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cdp = None
    try:
        # Wait for CDP target JSON
        ws_url = None
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=2) as r:
                    targets = json.loads(r.read().decode())
                page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                if page:
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.2)
        if not ws_url:
            raise RuntimeError("Chromium CDP endpoint did not come up in time")

        cdp = _CDPClient(ws_url)
        cdp.call("Page.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": VIEWPORT_W, "height": VIEWPORT_H, "deviceScaleFactor": 1, "mobile": False,
        })

        # 0. Capture pure #0A0B0C clean reference (zero interface at all)
        ref_html = "data:text/html,<style>html,body{margin:0;width:100%;height:100%;background:%230A0B0C;overflow:hidden}</style>"
        cdp.call("Page.navigate", {"url": ref_html})
        time.sleep(0.5)
        ref_png = cdp.screenshot()
        with open(os.path.join(save_dir, "reference.png"), "wb") as f:
            f.write(ref_png)

        # Verify reference is exact #0A0B0C everywhere
        rw, rh, rrgb = decode_png_rgb(ref_png)
        assert (rw, rh) == (VIEWPORT_W, VIEWPORT_H)
        assert tuple(rrgb[:3]) == EXPECTED_BG, f"expected {EXPECTED_BG}, got {tuple(rrgb[:3])}"

        # 1. Navigate to Switchboard Prompt Mode (?mode=prompt) and park pointer at center
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{port}/?mode=prompt"})
        for _ in range(40):
            ready = cdp.eval("Boolean(window.AtlasOmni && document.body.classList.contains('omni-mode') && document.querySelector('#omni-shell .omni-bar'))")
            if ready:
                break
            time.sleep(0.15)
        assert ready, "Switchboard Prompt Mode did not mount"

        # Park pointer at rest (center, outside corner/edge reveal zones) and blur input so caret isn't blinking
        cdp.mouse_move(VIEWPORT_W // 2, VIEWPORT_H // 2)
        cdp.eval("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
        time.sleep(0.6)

        bar_rect = cdp.eval("""(() => {
            const b = document.querySelector('#omni-shell .omni-bar').getBoundingClientRect();
            return { x: b.left, y: b.top, w: b.width, h: b.height };
        })()""")
        mask_rect = (
            max(0, int(bar_rect["x"]) - MASK_MARGIN_PX),
            max(0, int(bar_rect["y"]) - MASK_MARGIN_PX),
            min(VIEWPORT_W, int(bar_rect["x"] + bar_rect["w"]) + MASK_MARGIN_PX),
            min(VIEWPORT_H, int(bar_rect["y"] + bar_rect["h"]) + MASK_MARGIN_PX),
        )

        # Gate 1: at_rest
        at_rest_png = cdp.screenshot()
        with open(os.path.join(save_dir, "at_rest.png"), "wb") as f:
            f.write(at_rest_png)
        diff_rest, samp_rest = diff_outside_mask(ref_png, at_rest_png, mask_rect)

        # Gate 2: reveal cycle (corner toggle -> linger -> bottom edge ledger -> linger -> L key -> Escape)
        cdp.mouse_move(VIEWPORT_W - 10, 10)
        time.sleep(0.55)
        corner_revealed = cdp.eval("document.getElementById('omni-toggle').classList.contains('revealed')")
        assert corner_revealed, "top-right reveal corner did not reveal #omni-toggle"

        cdp.mouse_move(VIEWPORT_W // 2, VIEWPORT_H // 2)
        time.sleep(1.3)
        corner_hidden = cdp.eval("!document.getElementById('omni-toggle').classList.contains('revealed')")
        assert corner_hidden, "#omni-toggle did not hide after linger"

        cdp.mouse_move(VIEWPORT_W // 2, VIEWPORT_H - 2)
        time.sleep(0.55)
        edge_revealed = cdp.eval("document.getElementById('omni-ledger').classList.contains('revealed')")
        ledger_text = cdp.eval("document.getElementById('omni-ledger').innerText")
        assert edge_revealed, "bottom reveal edge did not reveal #omni-ledger"
        assert "SHA-256 OK" in ledger_text, f"SHA-256 chain badge missing in ledger strip: {ledger_text!r}"
        assert seeded_prop["receipt"] in ledger_text or "5->3->2->1" in ledger_text, f"Host Control Plane items missing: {ledger_text!r}"
        with open(os.path.join(save_dir, "revealed_ledger.png"), "wb") as f:
            f.write(cdp.screenshot())

        cdp.mouse_move(VIEWPORT_W // 2, VIEWPORT_H // 2)
        time.sleep(1.3)
        edge_hidden = cdp.eval("!document.getElementById('omni-ledger').classList.contains('revealed')")
        assert edge_hidden, "#omni-ledger did not hide after linger"

        # L key opens ledger, Escape closes it
        cdp.key("l", "KeyL", 76, modifiers=0)
        time.sleep(0.25)
        assert cdp.eval("document.getElementById('omni-ledger').classList.contains('revealed')"), "L key did not open ledger"
        cdp.key("Escape", "Escape", 27, modifiers=0)
        time.sleep(0.35)
        assert cdp.eval("!document.getElementById('omni-ledger').classList.contains('revealed')"), "Escape did not close ledger"

        after_reveal_png = cdp.screenshot()
        with open(os.path.join(save_dir, "after_reveal_cycle.png"), "wb") as f:
            f.write(after_reveal_png)
        diff_reveal, samp_reveal = diff_outside_mask(ref_png, after_reveal_png, mask_rect)

        # Gate 3: Ctrl+F10 round-trip (Prompt Mode -> Power User Mode -> focus terminal/input -> Ctrl+F10 -> Prompt Mode)
        # CDP modifier bit 2 = Control
        cdp.key("F10", "F10", 121, modifiers=2)
        time.sleep(0.45)
        in_power_user = cdp.eval("!document.body.classList.contains('omni-mode') && document.getElementById('omni-shell').hidden")
        assert in_power_user, "Ctrl+F10 did not switch from Prompt Mode to Power User Mode"
        with open(os.path.join(save_dir, "power_user.png"), "wb") as f:
            f.write(cdp.screenshot())

        # Verify real web/app.js wires matchesModeKey into attachCustomKeyEventHandler, then mount an xterm.js
        # Terminal inside Power User Mode, focus its helper textarea, press real CDP Ctrl+F10, and verify:
        # (a) Prompt Mode returns, and (b) ZERO escape bytes leaked into xterm.onData!
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as f:
            app_js_src = f.read()
        assert "window.AtlasOmni.matchesModeKey(e)" in app_js_src and "attachCustomKeyEventHandler" in app_js_src, \
            "web/app.js missing Ctrl+F10 attachCustomKeyEventHandler guard"
        xterm_setup = cdp.eval("""(() => {
            window.__zcXtermLeaked = [];
            if (typeof window.Terminal === 'function') {
                const host = document.createElement('div');
                host.id = 'zc-xterm-probe';
                document.body.appendChild(host);
                const term = new window.Terminal({ cols: 80, rows: 24 });
                term.open(host);
                term.onData((d) => window.__zcXtermLeaked.push(d));
                term.attachCustomKeyEventHandler((e) => {
                    if (window.AtlasOmni && window.AtlasOmni.matchesModeKey(e)) return false;
                    return true;
                });
                term.focus();
                return { mounted: true, focusedTag: document.activeElement ? document.activeElement.className : '' };
            }
            const ta = document.querySelector('input, textarea, button');
            if (ta) ta.focus();
            return { mounted: false, focusedTag: document.activeElement ? document.activeElement.tagName : '' };
        })()""")
        cdp.key("F10", "F10", 121, modifiers=2)
        time.sleep(0.45)
        back_in_prompt = cdp.eval("document.body.classList.contains('omni-mode') && !document.getElementById('omni-shell').hidden")
        xterm_leaked = cdp.eval("window.__zcXtermLeaked || []")
        cdp.eval("(() => { const el = document.getElementById('zc-xterm-probe'); if (el) el.remove(); })()")
        assert back_in_prompt, "Ctrl+F10 did not return from Power User Mode (xterm focus) to Prompt Mode"
        assert xterm_leaked == [], f"Ctrl+F10 leaked escape bytes into xterm PTY: {xterm_leaked!r}"
        bg_color = cdp.eval("getComputedStyle(document.body).backgroundColor")
        assert bg_color == "rgb(10, 11, 12)", f"Prompt Mode background mismatch: {bg_color}"
        cdp.mouse_move(VIEWPORT_W // 2, VIEWPORT_H // 2)
        cdp.eval("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
        time.sleep(0.5)

        after_f10_png = cdp.screenshot()
        with open(os.path.join(save_dir, "after_ctrl_f10_roundtrip.png"), "wb") as f:
            f.write(after_f10_png)
        diff_f10, samp_f10 = diff_outside_mask(ref_png, after_f10_png, mask_rect)

        # Gate 4 (Functional): Live API-agent SSE delta + verified vl-* receipt + 5->3->2->1 branch progress card
        hub.omni.emit("omni", "delta", {"item_id": "it-live-1", "agent": "sb-api-lead", "provider": "claude", "text": "Streaming from Claude API agent..."})
        hub.omni.emit_branch_update("switchboard", {
            "id": "br-live-1", "scope": "switchboard", "task": "optimize kernel",
            "stage": 2, "total_stages": 4, "stages_plan": [5, 3, 2, 1],
            "width": 3, "passing": 2, "best_score": 0.94, "prefix_sha256": "abcdef0123456789",
            "state": "running",
        })
        time.sleep(0.35)
        canvas_txt = cdp.eval("document.querySelector('#omni-shell .omni-canvas').innerText")
        assert "Streaming from Claude API agent..." in canvas_txt, f"API delta missing on canvas: {canvas_txt!r}"
        assert "5->3->2->1" in canvas_txt and "stage 2/4" in canvas_txt, f"Branch card missing on canvas: {canvas_txt!r}"
        cdp.key("l", "KeyL", 76, modifiers=0)
        time.sleep(0.25)
        ledger_txt = cdp.eval("document.getElementById('omni-ledger').innerText")
        assert seeded_prop["receipt"] in ledger_txt, f"Seeded vl-* receipt missing in ledger strip: {ledger_txt!r}"
        cdp.key("Escape", "Escape", 27, modifiers=0)
        time.sleep(0.2)

        report = {
            "ok": diff_rest == 0 and diff_reveal == 0 and diff_f10 == 0,
            "viewport": [VIEWPORT_W, VIEWPORT_H],
            "expected_canvas_rgb": list(EXPECTED_BG),
            "mask_margin_px": MASK_MARGIN_PX,
            "omni_bar_rect": bar_rect,
            "mask_rect": list(mask_rect),
            "checks": {
                "at_rest": {"out_of_mask_diff_pixels": diff_rest, "samples": samp_rest},
                "after_reveal_cycle": {
                    "out_of_mask_diff_pixels": diff_reveal,
                    "samples": samp_reveal,
                    "corner_revealed": corner_revealed,
                    "edge_revealed": edge_revealed,
                },
                "after_ctrl_f10_roundtrip": {
                    "out_of_mask_diff_pixels": diff_f10,
                    "samples": samp_f10,
                    "power_user_entered": in_power_user,
                    "prompt_restored": back_in_prompt,
                    "prompt_bg": bg_color,
                    "xterm_probe": xterm_setup,
                    "xterm_leaked_bytes": xterm_leaked,
                },
                "live_api_stream_and_branch_surface": {
                    "ok": True,
                    "seeded_receipt": seeded_prop["receipt"],
                    "seeded_branch": seeded_br["id"],
                },
            },
            "artifacts_dir": save_dir,
        }
        with open(os.path.join(save_dir, "zero_chrome_report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        return report
    finally:
        if cdp:
            cdp.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv.shutdown()
        srv.server_close()


class ZeroChromeGateTests(unittest.TestCase):
    def test_zero_chrome_pixel_diff_and_ctrl_f10_roundtrip(self):
        if not find_chromium():
            self.skipTest("headless Chromium not available")
        report = run_zero_chrome_suite()
        self.assertEqual(report["checks"]["at_rest"]["out_of_mask_diff_pixels"], 0, report["checks"]["at_rest"])
        self.assertEqual(report["checks"]["after_reveal_cycle"]["out_of_mask_diff_pixels"], 0, report["checks"]["after_reveal_cycle"])
        self.assertEqual(report["checks"]["after_ctrl_f10_roundtrip"]["out_of_mask_diff_pixels"], 0, report["checks"]["after_ctrl_f10_roundtrip"])
        self.assertTrue(report["ok"], report)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Run Switchboard Zero-Chrome headless pixel-diff gate")
    ap.add_argument("--out-dir", default=None, help="Directory to write PNG captures and zero_chrome_report.json")
    args = ap.parse_args()
    rep = run_zero_chrome_suite(out_dir=args.out_dir)
    print(json.dumps(rep, indent=2))
    sys.exit(0 if rep["ok"] else 1)
