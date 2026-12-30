#!/usr/bin/env python3
"""Switchboard Native Window (GTK3 + native libvte + WebKit2GTK).

Replaces Electron (`switchboard-window.service`) with zero feature loss and zero
interruption to terminal typing during Switchboard updates:
  - Topbar, Overview, Projects, Fleet, Queue, Inbox, Insights, Glossary, Viz, Omni Prompt Mode,
    and per-pane headers render in WebKit2GTK (`http://127.0.0.1:8802/?native_vte=1`).
  - Active terminal panes (up to 4) are native C `Vte.Terminal` widgets positioned via
    `Gtk.Overlay` (`get-child-position`) and connected DIRECTLY to
    `~/.local/state/switchboard/pty/<agent>.sock` (zero WebSockets, zero `hub.py` in the typing path).
  - Control-plane hub updates and even WebKit chrome reloads NEVER disconnect, blank, reset,
    or steal keyboard focus from an active `Vte.Terminal` pane.
"""
import argparse
import fcntl
import json
import os
import pwd
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Vte", "2.91")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from pty_bridge import DirectPtyPane, PTY_DIR  # noqa: E402

_REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
TITLE = os.environ.get("SB_WINDOW_TITLE", "Switchboard")
DEFAULT_HUB = os.environ.get("SWITCHBOARD_URL", "http://127.0.0.1:8802/").rstrip("/") + "/"
STATE_DIR = Path(os.environ.get("SB_STATE", str(_REAL_HOME / ".local/state/switchboard")))
OWNER_TOKEN_PATH = STATE_DIR / "owner.token"
CONFIG_DIR = _REAL_HOME / ".config/switchboard-native"
WINDOW_STATE_PATH = CONFIG_DIR / "window-state.json"

# Injected into WebKit before any script executes: tells web/app.js that native GTK VTE slots handle terminals.
_INIT_SCRIPT = """
(function() {
  window.__SB_NATIVE_VTE = true;
  window.__sbNativePost = function(payload) {
    try {
      if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.sbNative) {
        window.webkit.messageHandlers.sbNative.postMessage(JSON.stringify(payload));
      }
    } catch (_) {}
  };
})();
"""


def read_owner_token() -> str | None:
    try:
        tok = OWNER_TOKEN_PATH.read_text(encoding="utf-8").strip()
        return tok if len(tok) >= 32 and not any(c.isspace() for c in tok) else None
    except OSError:
        return None


def is_loopback_origin(url_str: str) -> bool:
    try:
        h = (urllib.parse.urlparse(url_str).hostname or "").lower()
        return h in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


def open_external(url: str):
    if not url or not url.lower().startswith(("http://", "https://")):
        return
    try:
        subprocess.Popen(
            ["gio", "open", url],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def load_window_state() -> dict:
    try:
        return json.loads(WINDOW_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_window_state(patch: dict):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cur = load_window_state()
        cur.update(patch)
        WINDOW_STATE_PATH.write_text(json.dumps(cur, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass


def _hub_post(hub_origin: str, path: str, body=None, *, raw_bytes=None, content_type="application/json"):
    url = hub_origin.rstrip("/") + path
    tok = read_owner_token()
    data = raw_bytes if raw_bytes is not None else json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", content_type)
    if tok:
        req.add_header("X-Switchboard-Owner-Token", tok)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


class SwitchboardNativeWindow(Gtk.Window):
    def __init__(self, *, hub_url: str, wm_class: str, decorated: bool, shadow: bool, pty_dir: str = PTY_DIR):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.hub_url = hub_url
        parsed = urllib.parse.urlparse(hub_url)
        self.hub_origin = f"{parsed.scheme}://{parsed.netloc}"
        self.shadow = shadow
        self.pty_dir = pty_dir

        self._webkit_reloading = False
        self._occluded = False
        self._retry_timer_id = None
        self._zoom = float(load_window_state().get("zoom", 1.0))
        self._slot_rects = {}     # slot_idx -> (x, y, w, h)
        self._slot_visible = {}   # slot_idx -> bool (desired by web layout)
        self._last_layout_sig = None
        self._focused_slot = 0

        self.set_title(f"{TITLE} (Shadow)" if shadow else TITLE)
        self.set_wmclass(wm_class, wm_class)
        self.set_decorated(decorated)
        if shadow:
            self.set_focus_on_map(False)
        self.set_default_size(1440 if shadow else 1600, 900 if shadow else 1000)

        # Dark root CSS so no white flash ever appears on startup or resize
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            window, scrolledwindow, viewport { background-color: #0a0b0c; }
            scrollbar slider { background-color: #3a4044; min-width: 6px; border-radius: 3px; }
        """)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # WebKit2GTK data manager + UserContentManager (bridge from web/app.js -> native VTE slots)
        data_dir = CONFIG_DIR / ("webkit-shadow" if shadow else "webkit-data")
        cache_dir = CONFIG_DIR / ("webkit-shadow-cache" if shadow else "webkit-cache")
        data_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.data_mgr = WebKit2.WebsiteDataManager(
            base_data_directory=str(data_dir),
            base_cache_directory=str(cache_dir),
        )
        self.web_ctx = WebKit2.WebContext.new_with_website_data_manager(self.data_mgr)
        self.ucm = WebKit2.UserContentManager()
        self.ucm.add_script(WebKit2.UserScript(
            _INIT_SCRIPT,
            WebKit2.UserContentInjectedFrames.TOP_FRAME,
            WebKit2.UserScriptInjectionTime.START,
            None, None,
        ))
        self.ucm.register_script_message_handler("sbNative")
        self.ucm.connect("script-message-received::sbNative", self._on_js_message)

        self.webview = WebKit2.WebView(web_context=self.web_ctx, user_content_manager=self.ucm)
        settings = self.webview.get_settings()
        settings.set_enable_developer_extras(shadow)
        settings.set_enable_smooth_scrolling(True)
        settings.set_javascript_can_access_clipboard(True)
        # Native C Vte.Terminal handles all high-frequency terminal rendering; software WebKit avoids EGL/GL RSS bloat.
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)
        bg = Gdk.RGBA()
        bg.parse("#0a0b0c")
        self.webview.set_background_color(bg)
        self.webview.set_zoom_level(self._zoom)

        self.webview.connect("decide-policy", self._on_decide_policy)
        self.webview.connect("permission-request", self._on_permission_request)
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)
        self.webview.connect("web-process-terminated", self._on_web_process_gone)

        # Gtk.Overlay: base = WebKit2GTK dashboard chrome; overlay children = 4 native Vte.Terminal panes
        self.overlay = Gtk.Overlay()
        self.overlay.add(self.webview)
        self.overlay.connect("get-child-position", self._on_get_child_position)

        self.panes = []
        for idx in range(4):
            pane = DirectPtyPane(
                idx,
                pty_dir=self.pty_dir,
                on_paste_image=self._on_pane_paste_image,
                on_open_url=self._on_pane_open_url,
                on_state_change=self._on_pane_state_change,
                on_focus_in=self._on_pane_focus_in,
                on_nav=self._on_history_nav,
            )
            pane.set_font_size(round(10.0 * self._zoom, 1))
            pane.show_children()
            pane.widget.set_no_show_all(True)
            pane.widget.hide()
            self.overlay.add_overlay(pane.widget)
            self.panes.append(pane)
            self._slot_rects[idx] = (0, 0, 1, 1)
            self._slot_visible[idx] = False

        self.add(self.overlay)
        self.connect("key-press-event", self._on_window_key_press)
        self.connect("button-press-event", self._on_window_button_press)
        self.webview.connect("button-press-event", self._on_window_button_press)
        self.connect("destroy", self._on_destroy)

        self.show_all()
        self._load_hub(bootstrap_token=True)

    def _build_hub_load_url(self, bootstrap_token: bool = False) -> str:
        u = urllib.parse.urlparse(self.hub_url)
        q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        q["native_vte"] = ["1"]
        if bootstrap_token and is_loopback_origin(self.hub_url):
            tok = read_owner_token()
            if tok:
                q["token"] = [tok]
        qs = urllib.parse.urlencode(q, doseq=True)
        return urllib.parse.urlunparse((u.scheme, u.netloc, u.path or "/", u.params, qs, u.fragment))

    def _load_hub(self, *, bootstrap_token: bool = False):
        if self._retry_timer_id is not None:
            GLib.source_remove(self._retry_timer_id)
            self._retry_timer_id = None
        self._webkit_reloading = True
        self.webview.load_uri(self._build_hub_load_url(bootstrap_token=bootstrap_token))

    def _reload_chrome_preserving_terminals(self):
        """Reload WebKit dashboard chrome WITHOUT touching, hiding, or unfocusing live VTE terminals!"""
        self._webkit_reloading = True
        self.webview.reload_bypass_cache()

    def _set_zoom(self, new_zoom: float):
        self._zoom = round(max(0.6, min(2.0, float(new_zoom))), 2)
        self.webview.set_zoom_level(self._zoom)
        pt = round(10.0 * self._zoom, 1)
        for p in self.panes:
            p.set_font_size(pt)
        save_window_state({"zoom": self._zoom})
        GLib.timeout_add(60, lambda: (self._eval_js("if (window.__sbNativeSync) window.__sbNativeSync();"), False)[1])

    def _on_history_nav(self, direction: int):
        if direction < 0:
            if self.webview.can_go_back():
                self.webview.go_back()
            else:
                self._eval_js("window.history.back();")
        elif direction > 0:
            if self.webview.can_go_forward():
                self.webview.go_forward()
            else:
                self._eval_js("window.history.forward();")

    def _on_window_button_press(self, _widget, ev):
        if ev.button == 8:
            self._on_history_nav(-1)
            return True
        if ev.button == 9:
            self._on_history_nav(1)
            return True
        return False

    def _eval_js(self, code: str):
        if hasattr(self.webview, "evaluate_javascript"):
            self.webview.evaluate_javascript(code, -1, None, None, None, None, None)
        else:
            self.webview.run_javascript(code, None, None, None)

    def _on_window_key_press(self, _win, ev):
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(ev.state & Gdk.ModifierType.MOD1_MASK)
        shift = bool(ev.state & Gdk.ModifierType.SHIFT_MASK)
        key = Gdk.keyval_name(ev.keyval) or ""
        # Ctrl+F10 toggles Omni Prompt Mode: forward to WebKit even if a VTE terminal currently has focus!
        if ctrl and not alt and not shift and key == "F10":
            self._eval_js(
                "window.dispatchEvent(new KeyboardEvent('keydown', {key:'F10', code:'F10', ctrlKey:true, bubbles:true, cancelable:true}));"
            )
            return True
        # F5 or Ctrl+Shift+R reloads dashboard chrome WITHOUT disturbing active VTE terminals
        if key == "F5" or (ctrl and shift and key in ("r", "R")):
            self._reload_chrome_preserving_terminals()
            return True
        # Ctrl+Plus / Ctrl+Minus / Ctrl+0 zoom both WebKit and VTE uniformly
        if ctrl and not alt and key in ("equal", "plus", "KP_Add"):
            self._set_zoom(self._zoom + 0.1)
            return True
        if ctrl and not alt and key in ("minus", "underscore", "KP_Subtract"):
            self._set_zoom(self._zoom - 0.1)
            return True
        if ctrl and not alt and key in ("0", "KP_0"):
            self._set_zoom(1.0)
            return True
        # Alt+Left / Alt+Right navigate browser/dashboard history
        if alt and not ctrl and not shift and key == "Left":
            self._on_history_nav(-1)
            return True
        if alt and not ctrl and not shift and key == "Right":
            self._on_history_nav(1)
            return True
        return False

    def _on_decide_policy(self, _wv, decision, decision_type):
        if decision_type in (
            WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
            WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
        ):
            nav = decision.get_navigation_action()
            uri = nav.get_request().get_uri() or ""
            if uri.startswith("data:") or uri.startswith("about:") or uri.startswith(self.hub_origin):
                if decision_type == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
                    self.webview.load_uri(uri)
                    decision.ignore()
                    return True
                return False
            decision.ignore()
            open_external(uri)
            return True
        return False

    def _on_permission_request(self, _wv, req):
        if isinstance(req, WebKit2.NotificationPermissionRequest):
            req.allow()
            return True
        req.deny()
        return True

    def _on_load_changed(self, _wv, load_event):
        if load_event == WebKit2.LoadEvent.STARTED:
            self._webkit_reloading = True
        elif load_event == WebKit2.LoadEvent.FINISHED:
            self._webkit_reloading = False
            self.webview.set_zoom_level(self._zoom)
            # Re-sync pane rects from the freshly loaded dashboard
            self._eval_js("if (window.__sbNativeSync) window.__sbNativeSync();")

    def _on_load_failed(self, _wv, _event, failed_uri, _err):
        if failed_uri and failed_uri.startswith(self.hub_origin):
            # Hub is momentarily restarting — KEEP ANY ACTIVE VTE TERMINALS VISIBLE AND LIVE!
            if self._retry_timer_id is None:
                def _retry():
                    self._retry_timer_id = None
                    self._load_hub(bootstrap_token=False)
                    return False
                self._retry_timer_id = GLib.timeout_add(1500, _retry)
            return True
        return False

    def _on_web_process_gone(self, _wv, _reason):
        # Even if WebKit crashes, native VTE terminals stay alive & connected to ptyholder!
        GLib.timeout_add(800, lambda: (self._load_hub(bootstrap_token=True), False)[1])
        return True

    def _on_get_child_position(self, _overlay, widget, alloc):
        for idx, p in enumerate(self.panes):
            if p.widget is widget:
                x, y, w, h = self._slot_rects.get(idx, (0, 0, 1, 1))
                alloc.x = max(0, int(round(x)))
                alloc.y = max(0, int(round(y)))
                alloc.width = max(1, int(round(w)))
                alloc.height = max(1, int(round(h)))
                return True
        return False

    def _apply_slot_visibility(self):
        sig = (
            self._occluded,
            tuple(
                (
                    bool(self._slot_visible.get(idx)) and (not self._occluded) and bool(p.agent_id),
                    tuple(int(round(v)) for v in self._slot_rects.get(idx, (0, 0, 0, 0))),
                )
                for idx, p in enumerate(self.panes)
            ),
        )
        if sig == self._last_layout_sig:
            return
        self._last_layout_sig = sig
        for idx, p in enumerate(self.panes):
            want = bool(self._slot_visible.get(idx)) and (not self._occluded) and bool(p.agent_id)
            x, y, w, h = self._slot_rects.get(idx, (0, 0, 0, 0))
            if want and w >= 20 and h >= 20:
                p.show_children()
                p.widget.show()
            else:
                p.widget.hide()
        self.overlay.queue_resize()

    def _on_js_message(self, _ucm, js_result):
        try:
            raw = js_result.get_js_value().to_string()
            msg = json.loads(raw)
        except Exception:
            return
        mtype = msg.get("type")
        if mtype == "layout":
            # Ignore empty/unmounted layout signals while WebKit is mid-reload so terminals never blink
            if self._webkit_reloading and not any(s.get("visible") for s in (msg.get("slots") or [])):
                return
            self._occluded = bool(msg.get("occluded"))
            seen = set()
            for slot in msg.get("slots") or []:
                idx = int(slot.get("slot", -1))
                if not (0 <= idx < 4):
                    continue
                seen.add(idx)
                aid = slot.get("agent_id") or None
                vis = bool(slot.get("visible")) and not bool(slot.get("blind")) and not bool(slot.get("omni")) and bool(aid)
                rect = slot.get("rect") or {}
                w = float(rect.get("w", 0))
                h = float(rect.get("h", 0))
                x = float(rect.get("x", 0))
                y = float(rect.get("y", 0))
                vw = float(msg.get("vw") or 0)
                vh = float(msg.get("vh") or 0)
                wv_alloc = self.webview.get_allocation()
                sx = (wv_alloc.width / vw) if (vw > 0 and wv_alloc.width > 0) else 1.0
                sy = (wv_alloc.height / vh) if (vh > 0 and wv_alloc.height > 0) else 1.0
                self._slot_rects[idx] = (x * sx, y * sy, w * sx, h * sy)
                self._slot_visible[idx] = vis
                pane = self.panes[idx]
                if aid != pane.agent_id:
                    pane.set_agent(aid)
                elif vis and aid and not pane._connected:
                    pane._connect_socket()
                # If agent is stopped and not held/blind, ask hub to start its ptyholder asynchronously
                if vis and aid and slot.get("autostart") and not os.path.exists(pane.sock_path(aid)):
                    self._start_agent_async(aid)
            for idx in range(4):
                if idx not in seen:
                    self._slot_visible[idx] = False
            self._apply_slot_visibility()
            # Never steal focus from WebKit form inputs on routine layout syncs; only explicit `focus` messages grab focus.
        elif mtype == "occlude":
            if self._webkit_reloading:
                return
            self._occluded = bool(msg.get("occluded"))
            self._apply_slot_visibility()
        elif mtype == "focus":
            fidx = int(msg.get("slot", 0))
            if 0 <= fidx < 4 and self._slot_visible.get(fidx) and not self._occluded:
                self._focused_slot = fidx
                self.panes[fidx].focus()
        elif mtype == "redraw":
            idx = int(msg.get("slot", -1))
            if 0 <= idx < 4:
                self.panes[idx].redraw()
        elif mtype == "disconnect":
            idx = int(msg.get("slot", -1))
            if 0 <= idx < 4:
                self.panes[idx].set_agent(None)
                self._slot_visible[idx] = False
                self._apply_slot_visibility()

    def _start_agent_async(self, aid: str):
        def _run():
            try:
                _hub_post(self.hub_origin, f"/api/agents/{urllib.parse.quote(aid, safe='')}/start", {})
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def _on_pane_paste_image(self, slot_idx: int, aid: str | None, png_bytes: bytes):
        if not aid or not png_bytes:
            return
        if len(png_bytes) > 20 * 1024 * 1024:
            return

        def _upload():
            try:
                res = _hub_post(self.hub_origin, "/api/uploads", raw_bytes=png_bytes, content_type="image/png")
                path = res.get("path")
                if path:
                    GLib.idle_add(self.panes[slot_idx].send_text, path)
            except Exception:
                pass

        threading.Thread(target=_upload, daemon=True).start()

    def _on_pane_open_url(self, url: str, aid: str | None):
        def _open():
            try:
                _hub_post(self.hub_origin, "/api/open", {"target": url, "agent": aid or ""})
            except Exception:
                open_external(url)
        threading.Thread(target=_open, daemon=True).start()

    def _on_pane_state_change(self, slot_idx: int, aid: str | None, state: str, detail: str):
        js = f"if (window.__sbNativePaneState) window.__sbNativePaneState({slot_idx}, {json.dumps(aid)}, {json.dumps(state)}, {json.dumps(detail)});"
        GLib.idle_add(lambda: (self._eval_js(js), False)[1])

    def _on_pane_focus_in(self, slot_idx: int, aid: str | None):
        self._focused_slot = slot_idx
        js = f"if (window.__sbNativePaneFocused) window.__sbNativePaneFocused({slot_idx}, {json.dumps(aid)});"
        GLib.idle_add(lambda: (self._eval_js(js), False)[1])

    def _on_destroy(self, *_args):
        for p in self.panes:
            p.destroy()
        Gtk.main_quit()


def acquire_single_instance_lock(shadow: bool):
    lock_dir = _REAL_HOME / ".cache"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ("switchboard-native-shadow.lock" if shadow else "switchboard-native.lock")
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.write(str(os.getpid()) + "\n")
    fh.flush()
    return fh


def main():
    ap = argparse.ArgumentParser(description="Switchboard Native GTK3 + VTE + WebKit2GTK Window")
    ap.add_argument("--hub", default=DEFAULT_HUB, help="Switchboard hub URL (default: http://127.0.0.1:8802/)")
    ap.add_argument("--shadow", action="store_true", help="Launch side-by-side shadow window without touching live window")
    ap.add_argument("--wm-class", default=None, help="Override X11 WM_CLASS (default: switchboard-native or switchboard-native-shadow)")
    ap.add_argument("--decorated", action="store_true", help="Show window titlebar (default: frameless in live, decorated in shadow)")
    args = ap.parse_args()

    wm_class = args.wm_class or (os.environ.get("SB_WM_CLASS", "switchboard-native") + "-shadow" if args.shadow else os.environ.get("SB_WM_CLASS", "switchboard-native"))
    GLib.set_prgname(wm_class)
    GLib.set_application_name(TITLE)

    lock_fh = acquire_single_instance_lock(args.shadow)
    if lock_fh is None:
        print(f"sb_window: another {'shadow ' if args.shadow else ''}instance is already running", file=sys.stderr)
        sys.exit(0)

    signal.signal(signal.SIGINT, lambda *_: Gtk.main_quit())
    signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())

    _win = SwitchboardNativeWindow(
        hub_url=args.hub,
        wm_class=wm_class,
        decorated=(args.decorated or args.shadow),
        shadow=args.shadow,
    )
    Gtk.main()


if __name__ == "__main__":
    main()
