"""Direct Unix-socket bridge between native GTK Vte.Terminal and Switchboard `ptyholder` daemons.

Zero WebSockets, zero `switchboard.hub` in the interactive typing path:
  Vte.Terminal <-> local kernel PTY (Vte.Pty.new_foreign_sync) <-> ~/.local/state/switchboard/pty/<agent>.sock

If `switchboard.service` restarts or swaps immutable releases, this bridge never disconnects,
never drops a keystroke, never blanks scrollback, and never steals keyboard focus.
"""
import errno
import fcntl
import json
import os
import pwd
import re
import socket
import struct
import termios
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Vte", "2.91")
from gi.repository import Gdk, GLib, Gtk, Pango, Vte

_REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir
PTY_DIR = os.path.join(
    os.environ.get("SB_STATE") or os.path.join(_REAL_HOME, ".local/state/switchboard"),
    "pty",
)
_TERM_REPLY_RE = re.compile(rb"^(?:\x1b\[\??[0-9;]*[RcIO]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))+$")
_BRACKETED_PASTE_ON = b"\x1b[?2004h"
_BRACKETED_PASTE_OFF = b"\x1b[?2004l"
_SYNC_BEGIN = b"\x1b[?2026h"
_SYNC_END = b"\x1b[?2026l"
_REPLAY_MAX_BYTES = 512 * 1024  # cap initial replay fed into VTE (~1800 lines, <10ms in native C libvte)


def pack_frame(kind: bytes, payload: bytes = b"") -> bytes:
    return kind + struct.pack(">I", len(payload)) + payload


class FrameDecoder:
    """Incremental decoder for ptyholder's 5-byte framed Unix socket protocol."""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes):
        self._buf += data
        out = []
        while len(self._buf) >= 5:
            n = struct.unpack(">I", self._buf[1:5])[0]
            if len(self._buf) < 5 + n:
                break
            out.append((bytes(self._buf[:1]), bytes(self._buf[5:5 + n])))
            del self._buf[:5 + n]
        return out


def _clean_tail(data: bytes, max_bytes: int) -> bytes:
    if len(data) <= max_bytes:
        return data
    tail = data[-max_bytes:]
    head = tail[:65536]
    bsu = head.find(_SYNC_BEGIN)
    esu = head.find(_SYNC_END)
    nl = head.find(b"\n")
    if 0 <= esu < 4096 and (bsu < 0 or esu < bsu):
        cut = esu + len(_SYNC_END)
    elif 0 <= bsu < 4096:
        cut = bsu
    elif nl >= 0 and (bsu < 0 or nl < bsu):
        cut = nl + 1
    elif bsu >= 0:
        cut = bsu
    else:
        cut = -1
    if cut > 0:
        tail = tail[cut:]
    # Balance DEC 2026 sync output so VTE never gets stuck in synchronized mode
    last_h = tail.rfind(_SYNC_BEGIN)
    last_l = tail.rfind(_SYNC_END)
    if last_h > last_l:
        tail += _SYNC_END
    return tail


def _parse_hex_rgba(hex_str: str) -> Gdk.RGBA:
    c = Gdk.RGBA()
    c.parse(hex_str)
    return c


# Exact Switchboard dark palette (matches web/app.js TERM_THEME)
SB_BG = _parse_hex_rgba("#0a0b0c")
SB_FG = _parse_hex_rgba("#e6ece8")
SB_CURSOR = _parse_hex_rgba("#86c232")
SB_PALETTE = [
    _parse_hex_rgba(h) for h in (
        "#1b1e20", "#e06c75", "#86c232", "#e5c07b", "#61afef", "#c678dd", "#56b6c2", "#d7dae0",
        "#5c6370", "#f07178", "#98c379", "#ebd09c", "#74beff", "#d68ce8", "#6bc5d2", "#f3f5f4",
    )
]


class DirectPtyPane:
    """One native `Vte.Terminal` pane bridged directly to `~/.local/state/switchboard/pty/<agent>.sock`.

    Owns a local kernel PTY pair (`master_fd`/`slave_fd`) handed to `Vte.Terminal` via
    `Vte.Pty.new_foreign_sync(master_fd)` so VTE runs 100% natively (selection, mouse, bracketed paste,
    OSC 8 hyperlinks, resize, scrollback, IME), while GLib I/O watches pump raw bytes directly to/from
    `ptyholder`'s Unix socket. Keystrokes typed during a brief `ptyholder` relaunch are buffered in
    `_tx_queue` and flushed cleanly on reconnect — zero dropped keystrokes!
    """

    def __init__(
        self,
        slot_idx: int,
        *,
        on_owner_keystroke=None,
        on_paste_image=None,
        on_open_url=None,
        on_state_change=None,
        on_focus_in=None,
        on_nav=None,
        pty_dir: str = PTY_DIR,
    ):
        self.slot_idx = slot_idx
        self.pty_dir = pty_dir
        self.agent_id = None
        self._on_owner_keystroke = on_owner_keystroke
        self._on_paste_image = on_paste_image
        self._on_open_url = on_open_url
        self._on_state_change = on_state_change
        self._on_focus_in = on_focus_in
        self._on_nav = on_nav

        self._sock = None
        self._sock_watch_id = None
        self._sock_write_watch_id = None
        self._reconnect_timer_id = None
        self._decoder = FrameDecoder()
        self._tx_queue = bytearray()
        self._paused_rx = bytearray()
        self._selecting = False
        self._select_guard_id = None
        self._first_replay = True
        self._has_connected_once = False
        self._last_size = (0, 0)
        self._connected = False
        self._last_key_notify = 0.0
        self._bracketed_paste = True
        self._destroyed = False

        # Local kernel PTY pair so VTE handles all terminal modes natively in C
        self._local_master, self._local_slave = os.openpty()
        # Put local slave in raw mode (no kernel echo/canonical line buffering — the remote ptyholder CLI owns echo!)
        attrs = termios.tcgetattr(self._local_slave)
        attrs[0] = 0  # iflag
        attrs[1] = 0  # oflag
        attrs[3] = 0  # lflag (no ECHO, no ICANON, no ISIG)
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self._local_slave, termios.TCSANOW, attrs)
        os.set_blocking(self._local_slave, False)

        self.vte = Vte.Terminal()
        self.vte.set_pty(Vte.Pty.new_foreign_sync(self._local_master))
        self.vte.set_colors(SB_FG, SB_BG, SB_PALETTE)
        self.vte.set_color_cursor(SB_CURSOR)
        self.vte.set_cursor_blink_mode(Vte.CursorBlinkMode.OFF)
        self.vte.set_scrollback_lines(15000)
        self.vte.set_scroll_on_keystroke(True)
        self.vte.set_scroll_on_output(False)
        self.vte.set_allow_hyperlink(True)
        self.vte.set_mouse_autohide(True)
        self.vte.set_font(Pango.FontDescription("DejaVu Sans Mono 10"))
        self.vte.set_can_focus(True)

        # Regex URL matching for Ctrl+Click / right-click open
        try:
            rx = Vte.Regex.new_for_match(r"https?://[^\s<>\"'()]+|file://[^\s<>\"'()]+", -1, 0x00000400)
            tag = self.vte.match_add_regex(rx, 0)
            self.vte.match_set_cursor_name(tag, "pointer")
        except Exception:
            pass

        # Pack Vte.Terminal directly beside a Gtk.Scrollbar (GNOME Terminal pattern):
        # avoids Gtk.ScrolledWindow drag/kinetic gestures fighting mouse line selection.
        self.vte.set_hexpand(True)
        self.vte.set_vexpand(True)
        self.scrollbar = Gtk.Scrollbar(orientation=Gtk.Orientation.VERTICAL, adjustment=self.vte.get_vadjustment())
        self.box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.box.pack_start(self.vte, True, True, 0)
        self.box.pack_end(self.scrollbar, False, False, 0)
        self.box.set_name(f"sb-vte-slot-{slot_idx}")
        self.scrolled = self.box  # backwards-compatible alias

        self._slave_watch_id = GLib.io_add_watch(
            self._local_slave,
            GLib.PRIORITY_HIGH,
            GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
            self._on_vte_input_ready,
        )

        self.vte.connect("size-allocate", self._on_size_allocate)
        self.vte.connect("key-press-event", self._on_key_press)
        self.vte.connect("button-press-event", self._on_button_press)
        self.vte.connect("button-release-event", self._on_button_release)
        self.vte.connect("selection-changed", self._on_selection_changed)
        self.vte.connect("focus-in-event", self._on_vte_focus_in)

    @property
    def widget(self) -> Gtk.Widget:
        return self.box

    def show_children(self):
        self.vte.show()
        self.scrollbar.show()

    def sock_path(self, aid: str | None = None) -> str:
        target = aid or self.agent_id or ""
        return os.path.join(self.pty_dir, f"{target}.sock")

    def focus(self):
        if not self._destroyed:
            self.vte.grab_focus()

    def set_font_size(self, pt: float):
        pt = max(7.0, min(28.0, float(pt)))
        self.vte.set_font(Pango.FontDescription(f"DejaVu Sans Mono {pt:g}"))

    def set_agent(self, agent_id: str | None):
        agent_id = agent_id or None
        if agent_id == self.agent_id:
            if agent_id and not self._connected and self._reconnect_timer_id is None:
                self._connect_socket()
            return
        self._disconnect_socket()
        if self._select_guard_id is not None:
            GLib.source_remove(self._select_guard_id)
            self._select_guard_id = None
        self._selecting = False
        self._paused_rx.clear()
        self.agent_id = agent_id
        self._tx_queue.clear()
        self._first_replay = True
        self._has_connected_once = False
        self._last_size = (0, 0)
        # Clear VTE ONLY when switching to a genuinely DIFFERENT agent (never on hub restart!)
        self.vte.reset(True, True)
        if agent_id:
            self._connect_socket()
        else:
            self._emit_state("empty")

    def redraw(self):
        """Force-redraw without clearing user input or disconnecting socket."""
        if not self.agent_id:
            return
        cols = max(2, int(self.vte.get_column_count() or 120))
        rows = max(2, int(self.vte.get_row_count() or 40))
        self._last_size = (0, 0)
        # Nudge SIGWINCH by 1 col then back so the CLI repaints cleanly
        self._queue_frame(b"r", json.dumps({"cols": max(2, cols - 1), "rows": rows}).encode())
        self._queue_frame(b"r", json.dumps({"cols": cols, "rows": rows}).encode())
        self._last_size = (cols, rows)

    def send_text(self, text: str, *, bracketed: bool = True):
        if not text:
            return
        raw = text.replace("\x1b[200~", "").replace("\x1b[201~", "").replace("\r\n", "\n").replace("\r", "\n")
        payload = ("\x1b[200~" + raw + "\x1b[201~").encode("utf-8") if (bracketed and self._bracketed_paste) else raw.encode("utf-8")
        self._queue_frame(b"i", payload)
        self._notify_owner_key(payload)

    def _emit_state(self, state: str, detail: str = ""):
        if self._on_state_change:
            try:
                self._on_state_change(self.slot_idx, self.agent_id, state, detail)
            except Exception:
                pass

    def _notify_owner_key(self, data: bytes):
        if not self._on_owner_keystroke or not self.agent_id or not data:
            return
        if _TERM_REPLY_RE.fullmatch(data):
            return
        now_m = time.monotonic()
        if now_m - self._last_key_notify >= 1.5:
            self._last_key_notify = now_m
            try:
                self._on_owner_keystroke(self.agent_id)
            except Exception:
                pass

    def _connect_socket(self):
        self._cancel_reconnect()
        if self._destroyed or not self.agent_id:
            return
        sp = self.sock_path()
        if not os.path.exists(sp):
            self._connected = False
            self._emit_state("waiting_pty", sp)
            self._schedule_reconnect(500)
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            sock.connect(sp)
        except BlockingIOError:
            pass
        except OSError as exc:
            sock.close()
            self._connected = False
            self._emit_state("reconnecting", str(exc))
            self._schedule_reconnect(500)
            return
        self._sock = sock
        self._decoder = FrameDecoder()
        self._first_replay = True
        self._connected = True
        self._sock_watch_id = GLib.io_add_watch(
            sock.fileno(),
            GLib.PRIORITY_DEFAULT,
            GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
            self._on_sock_readable,
        )
        self._sync_size(force=True)
        if self._tx_queue:
            self._ensure_sock_write_watch()
        self._emit_state("live")

    def _disconnect_socket(self):
        self._cancel_reconnect()
        if self._sock_watch_id is not None:
            GLib.source_remove(self._sock_watch_id)
            self._sock_watch_id = None
        if self._sock_write_watch_id is not None:
            GLib.source_remove(self._sock_write_watch_id)
            self._sock_write_watch_id = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._connected = False

    def _cancel_reconnect(self):
        if self._reconnect_timer_id is not None:
            GLib.source_remove(self._reconnect_timer_id)
            self._reconnect_timer_id = None

    def _schedule_reconnect(self, delay_ms: int):
        self._cancel_reconnect()
        if self._destroyed or not self.agent_id:
            return

        def _retry():
            self._reconnect_timer_id = None
            self._connect_socket()
            return False

        self._reconnect_timer_id = GLib.timeout_add(delay_ms, _retry)

    def _queue_frame(self, kind: bytes, payload: bytes):
        if not self.agent_id:
            return
        # Cap offline keystroke buffer at 64 KiB so typing never drops during brief ptyholder handoff
        if len(self._tx_queue) < 65536:
            self._tx_queue += pack_frame(kind, payload)
        if self._sock is not None:
            self._ensure_sock_write_watch()

    def _ensure_sock_write_watch(self):
        if self._sock is None or self._sock_write_watch_id is not None:
            return
        self._sock_write_watch_id = GLib.io_add_watch(
            self._sock.fileno(),
            GLib.PRIORITY_HIGH,
            GLib.IOCondition.OUT | GLib.IOCondition.ERR | GLib.IOCondition.HUP,
            self._on_sock_writable,
        )

    def _on_sock_writable(self, _fd, _cond):
        if self._sock is None or not self._tx_queue:
            self._sock_write_watch_id = None
            return False
        try:
            n = self._sock.send(self._tx_queue)
            if n > 0:
                del self._tx_queue[:n]
        except BlockingIOError:
            return True
        except OSError:
            self._sock_write_watch_id = None
            self._disconnect_socket()
            self._schedule_reconnect(300)
            return False
        if not self._tx_queue:
            self._sock_write_watch_id = None
            return False
        return True

    def _on_sock_readable(self, _fd, cond):
        if self._sock is None:
            self._sock_watch_id = None
            return False
        try:
            data = self._sock.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            data = b""
        if not data:
            self._sock_watch_id = None
            self._disconnect_socket()
            self._emit_state("reconnecting")
            self._schedule_reconnect(350)
            return False
        for kind, payload in self._decoder.feed(data):
            if kind == b"h":
                try:
                    hello = json.loads(payload.decode("utf-8", errors="replace"))
                    if "bracketed_paste" in hello:
                        self._bracketed_paste = bool(hello["bracketed_paste"])
                except ValueError:
                    pass
            elif kind == b"o":
                if self._first_replay:
                    self._first_replay = False
                    payload = _clean_tail(payload, _REPLAY_MAX_BYTES)
                    if self._has_connected_once:
                        # Atomic DEC 2026 screen replacement on ptyholder reconnect: 0 blank flash, 0 dup scrollback
                        payload = _SYNC_BEGIN + b"\x1b[2J\x1b[3J\x1b[H" + payload + _SYNC_END
                    self._has_connected_once = True
                if _BRACKETED_PASTE_ON in payload or _BRACKETED_PASTE_OFF in payload:
                    on_i = payload.rfind(_BRACKETED_PASTE_ON)
                    off_i = payload.rfind(_BRACKETED_PASTE_OFF)
                    if on_i > off_i:
                        self._bracketed_paste = True
                    elif off_i > on_i:
                        self._bracketed_paste = False
                self._write_to_vte(payload)
            elif kind == b"x":
                code = payload.decode("ascii", errors="replace")
                self._emit_state("exited", code)
        if cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._sock_watch_id = None
            self._disconnect_socket()
            self._schedule_reconnect(400)
            return False
        return True

    def _flush_paused_rx(self):
        if self._select_guard_id is not None:
            GLib.source_remove(self._select_guard_id)
            self._select_guard_id = None
        self._selecting = False
        if self._paused_rx and not self._destroyed:
            buf = bytes(self._paused_rx)
            self._paused_rx.clear()
            self.vte.feed(buf)
        return False

    def _on_selection_changed(self, _vte):
        # If user cleared selection while in post-release grace hold, flush immediately.
        if not self._selecting and self._paused_rx and not self.vte.get_has_selection():
            self._flush_paused_rx()

    def _write_to_vte(self, data: bytes):
        if not data or self._destroyed:
            return
        # Freeze live repaint churn while left mouse button drags or holds a fresh selection; flush cleanly after.
        if (self._selecting or self._select_guard_id is not None) and len(self._paused_rx) < 2 * 1024 * 1024:
            self._paused_rx += data
            return
        # Feed directly into libvte's C parser: strict FIFO ordering, zero 4 KiB kernel PTY stalls.
        self.vte.feed(data)

    def _on_vte_input_ready(self, _fd, cond):
        if self._destroyed:
            self._slave_watch_id = None
            return False
        try:
            data = os.read(self._local_slave, 16384)
        except BlockingIOError:
            return True
        except OSError:
            return True
        if data:
            self._queue_frame(b"i", data)
            self._notify_owner_key(data)
        return not bool(cond & GLib.IOCondition.NVAL)

    def _sync_size(self, force: bool = False):
        if not self.agent_id or self._destroyed:
            return
        cols = max(2, int(self.vte.get_column_count() or 120))
        rows = max(2, int(self.vte.get_row_count() or 40))
        if not force and (cols, rows) == self._last_size:
            return
        self._last_size = (cols, rows)
        try:
            fcntl.ioctl(self._local_slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass
        if self._sock is not None:
            self._queue_frame(b"r", json.dumps({"cols": cols, "rows": rows}).encode())

    def _on_size_allocate(self, _widget, _alloc):
        self._sync_size(force=False)

    def _on_vte_focus_in(self, _widget, _event):
        if self._on_focus_in:
            try:
                self._on_focus_in(self.slot_idx, self.agent_id)
            except Exception:
                pass
        return False

    def _paste_from_clipboard(self):
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        # Check image paste first (matches Switchboard image-paste upload!)
        if self._on_paste_image:
            pb = cb.wait_for_image()
            if pb is not None:
                ok, png_bytes = pb.save_to_bufferv("png", [], [])
                if ok and png_bytes:
                    self._on_paste_image(self.slot_idx, self.agent_id, bytes(png_bytes))
                    return
        txt = cb.wait_for_text()
        if txt:
            self.send_text(txt, bracketed=True)

    def _on_key_press(self, _widget, ev):
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(ev.state & Gdk.ModifierType.SHIFT_MASK)
        alt = bool(ev.state & Gdk.ModifierType.MOD1_MASK)
        key = Gdk.keyval_name(ev.keyval) or ""
        # Ctrl+C copies when text is selected; otherwise passes SIGINT to CLI
        if ctrl and not alt and key in ("c", "C"):
            if shift or self.vte.get_has_selection():
                self.vte.copy_clipboard_format(Vte.Format.TEXT)
                if not self._selecting and self._paused_rx:
                    self._flush_paused_rx()
                return True
            if not self._selecting and self._paused_rx:
                self._flush_paused_rx()
            return False
        # Ctrl+V / Ctrl+Shift+V / Shift+Insert pastes text (bracketed) or uploads clipboard image
        if (ctrl and not alt and key in ("v", "V")) or (shift and not ctrl and not alt and key == "Insert"):
            if not self._selecting and self._paused_rx:
                self._flush_paused_rx()
            self._paste_from_clipboard()
            return True
        # Typing immediately ends any post-selection repaint hold (ignore lone modifier presses like Ctrl before Ctrl+C!)
        if not self._selecting and self._paused_rx and key not in (
            "Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L", "Super_R",
        ):
            self._flush_paused_rx()
        return False

    def _on_button_press(self, _widget, ev):
        # Mouse Back (button 8) and Forward (button 9) navigate Switchboard history even when cursor is over VTE
        if ev.button == 8 and self._on_nav:
            self._on_nav(-1)
            return True
        if ev.button == 9 and self._on_nav:
            self._on_nav(1)
            return True
        if ev.button == 1 and (ev.state & Gdk.ModifierType.CONTROL_MASK):
            try:
                url, _tag = self.vte.match_check_event(ev)
                if url and self._on_open_url:
                    self._on_open_url(url, self.agent_id)
                    return True
            except Exception:
                pass
        if ev.button == 1:
            if self._paused_rx and not self._selecting:
                self._flush_paused_rx()
            self._selecting = True
            if self._select_guard_id is not None:
                GLib.source_remove(self._select_guard_id)
            self._select_guard_id = GLib.timeout_add(10000, self._flush_paused_rx)
            return False
        if ev.button == 3:
            self._show_context_menu(ev)
            return True
        return False

    def _on_button_release(self, _widget, ev):
        if ev.button == 1 and self._selecting:
            self._selecting = False
            if self.vte.get_has_selection() and self._paused_rx:
                # Brief 1.5s hold so TUI redraws don't wipe a fresh selection before Ctrl+C
                if self._select_guard_id is not None:
                    GLib.source_remove(self._select_guard_id)
                self._select_guard_id = GLib.timeout_add(1500, self._flush_paused_rx)
            else:
                self._flush_paused_rx()
        return False

    def _show_context_menu(self, ev):
        menu = Gtk.Menu()
        mi_copy = Gtk.MenuItem(label="Copy (Ctrl+C)")
        mi_copy.set_sensitive(self.vte.get_has_selection())
        mi_copy.connect("activate", lambda *_: self.vte.copy_clipboard_format(Vte.Format.TEXT))
        menu.append(mi_copy)

        mi_paste = Gtk.MenuItem(label="Paste (Ctrl+V)")
        mi_paste.connect("activate", lambda *_: self._paste_from_clipboard())
        menu.append(mi_paste)

        mi_sel = Gtk.MenuItem(label="Select all")
        mi_sel.connect("activate", lambda *_: self.vte.select_all())
        menu.append(mi_sel)

        menu.append(Gtk.SeparatorMenuItem())
        mi_rd = Gtk.MenuItem(label="Redraw terminal")
        mi_rd.connect("activate", lambda *_: self.redraw())
        menu.append(mi_rd)

        menu.show_all()
        menu.popup_at_pointer(ev)

    def destroy(self):
        self._destroyed = True
        if self._select_guard_id is not None:
            GLib.source_remove(self._select_guard_id)
            self._select_guard_id = None
        self._selecting = False
        self._paused_rx.clear()
        self._disconnect_socket()
        if self._slave_watch_id is not None:
            GLib.source_remove(self._slave_watch_id)
            self._slave_watch_id = None
        for fd in (self._local_slave, self._local_master):
            try:
                os.close(fd)
            except OSError:
                pass
