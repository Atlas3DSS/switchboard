"""Terminal agents: each one is the interactive CLI (claude / codex) in a pty owned by a detached ptyholder
process. The hub keeps one connection per running holder: it mirrors the screen (vtscreen) to see busy/idle and
whether the composer is empty, fans the output out to browser WebSockets, and types `sb send` messages in exactly
once, confirming each one from the session transcript.
"""
import fcntl
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid

from . import airlock, autoclear, claims, collar, discovery, provider_ban, shared, stuck
from .ptyholder import KEEP, FrameReader, frame
from .store import INBOX, STATE, epoch, iso_from_epoch, new_id, now
from .vtscreen import Screen

PTY_DIR = os.path.join(STATE, "pty")
BATCHES = INBOX  # full text of each batch of waiting messages (owner-only batch-*.md files)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIRM_S = 180  # a typed message must be accepted into the CLI within this long
BATCH_MAX = 500  # everything waiting for an agent goes in as one batch (a backstop, not a split point)
INTERRUPT_AFTER_S = 120  # Codex/Hermes (and non-push fallback): one Esc after 2 min (docs/DELIVERY-PUSH.md)
PUSH_CEILING_S = 120  # 2-minute rule: no intra-agent message waits longer than this to be typed or paged
COMPOSER_IDLE_S = 60  # stray typo untouched this long (+ no owner keystrokes) + msg >= PUSH_CEILING_S -> clear
STRAY_COMPOSER_MAX_LEN = 3  # only 1-3 stray non-whitespace chars may be auto-cleared; real owner drafts are NEVER wiped
SAVED_DRAFTS = os.path.join(STATE, "saved_drafts.jsonl")
_TERM_REPLY_RE = re.compile(r"^(?:\x1b\[\??[0-9;]*[RcIO]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))+$")
_COMPOSER_STOP_RE = re.compile(
    r"(\?\s*for shortcuts|shift\+tab|esc to|alt\+m|ctrl\+|context left|bypass permissions|accept edits|"
    r"plan mode|auto mode|^\s*[⎿●✻✶✳✢·❯›»>])",
    re.I,
)


def _is_stray_composer(comp):
    """True only for an accidental 1-3 char stray typo (no spaces/newlines); never a real human draft."""
    s = (comp or "").strip()
    return 0 < len(s) <= STRAY_COMPOSER_MAX_LEN and not any(c.isspace() for c in s)


def is_owner_keystroke(data):
    """True when WebSocket terminal input carries real keystrokes/paste rather than automated terminal query replies."""
    return bool(data) and not bool(_TERM_REPLY_RE.fullmatch(data))
PUSH_STALE_S = 900  # accepted-but-unread for 15 min: one Esc (Claude) or owner page (docs/DELIVERY-PUSH.md §4)
ACCEPTED_IDLE_S = 30  # accepted-but-unread while idle this long: CLI dropped/lost it; requeue once or fail
PUSH_PROVIDERS = ("claude", "antigravity")
DELIVERY_DEFAULTS = {"push": False, "push_only": [], "push_off": []}
PUSH_NOTE = ("(This arrived while you were working. Finish the step you are on, then deal with it. "
             "If the sender needs an answer before your turn ends, reply with sb send.)")
ACCEPTED_WAIT = "waiting: typed; the agent reads it at its next step"
AGY_QUEUED_RX = re.compile(r"Sending to agent\.\.\.|Press up to edit queued messages|\(alt\+m to send immediately\)", re.I)
BATCH_KEEP_S = 7 * 86400
SCREEN_MAX_PENDING = 512 * 1024  # cap unparsed VT mirror bytes during multi-MB TUI redraw bursts
BROWSER_REPLAY_MAX = 256 * 1024  # cap initial browser replay (~900 lines, <30ms in xterm.js)
RESYNC_REPLAY_MAX = 128 * 1024   # cap in-band atomic resync (~450 lines, <15ms in xterm.js)
SYNC_TRIM_MAX = 128 * 1024       # trim single oversized TUI repaint frames to the last ~450 lines
SYNC_HOLD_MAX_S = 0.45           # never hold an unclosed DEC 2026 frame longer than 450ms
CLEAR_COALESCE_S = 0.05          # hold bare \x1b[2J up to 50ms so immediate redraws coalesce atomically
SYNC_BEGIN = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"
BRACKETED_PASTE_ON = b"\x1b[?2004h"
BRACKETED_PASTE_OFF = b"\x1b[?2004l"
BRACKETED_PASTE_CLIS = ("antigravity", "claude", "codex", "hermes")
CURSOR_HIDE = b"\x1b[?25l"
CURSOR_SHOW = b"\x1b[?25h"
CLEAR_SCREEN = b"\x1b[2J"
CLEAR_FULL = b"\x1b[0m\x1b[?25h\x1b[r\x1b[2J\x1b[3J\x1b[H"


_ESC_PREFIXES = (SYNC_BEGIN, SYNC_END, CLEAR_SCREEN)
_MAX_ESC_PREFIX = max(len(p) for p in _ESC_PREFIXES) - 1
_ESC_CARRY_HOLD_S = 0.05


def _trailing_esc_prefix_len(data):
    """If data ends with a proper prefix of SYNC_BEGIN/SYNC_END/CLEAR_SCREEN, return its length, else 0."""
    n = len(data)
    if not n:
        return 0
    start = max(0, n - _MAX_ESC_PREFIX)
    esc = data.rfind(b"\x1b", start)
    if esc < 0:
        return 0
    tail = data[esc:]
    for seq in _ESC_PREFIXES:
        if len(tail) < len(seq) and seq.startswith(tail):
            return len(tail)
    return 0


def balance_sync(data):
    """Ensure emitted bytes never leave DEC 2026 synchronized output open in xterm.js."""
    if not data:
        return b""
    last_h = data.rfind(SYNC_BEGIN)
    if last_h < 0:
        return data
    last_l = data.rfind(SYNC_END)
    if last_h > last_l:
        return data + SYNC_END
    return data


def clean_tail(data, max_bytes):
    """Return at most the last max_bytes of data, snapped forward to a clean line/frame/UTF-8 boundary."""
    if not data or len(data) <= max_bytes:
        return bytes(data) if not isinstance(data, bytes) else data
    tail = bytes(data[-max_bytes:])
    head = tail[:65536]
    # Inline TUIs like agy emit relative cursor moves inside \x1b[?2026h...\x1b[?2026l frames.
    # If a DEC 2026 boundary appears near the start of the slice, snap to it rather than an internal
    # newline so replay never begins mid-frame with orphaned relative cursor moves.
    bsu = head.find(SYNC_BEGIN)
    esu = head.find(SYNC_END)
    nl = head.find(b"\n")
    if 0 <= esu < 4096 and (bsu < 0 or esu < bsu):
        cut = esu + len(SYNC_END)
    elif 0 <= bsu < 4096:
        cut = bsu
    elif nl >= 0 and (bsu < 0 or nl < bsu):
        cut = nl + 1
    elif bsu >= 0:
        cut = bsu
    else:
        cut = -1
    if cut > 0:
        return tail[cut:]
    i = 0
    while i < min(8, len(tail)) and 0x80 <= tail[i] <= 0xBF:
        i += 1
    return tail[i:]


def strip_sync(data):
    """Remove inner DEC 2026 begin/end markers so an outer atomic sync frame never closes prematurely."""
    if not data:
        return b""
    return data.replace(SYNC_BEGIN, b"").replace(SYNC_END, b"")


def bracketed_paste_state(data, default=None):
    """Last DEC 2004 bracketed paste mode state in data (True/False), or default if absent."""
    if not data:
        return default
    last_on = data.rfind(BRACKETED_PASTE_ON)
    last_off = data.rfind(BRACKETED_PASTE_OFF)
    if last_on > last_off:
        return True
    if last_off > last_on:
        return False
    return default


def inject_bracketed_paste(payload, enabled):
    """Ensure payload leaves xterm.js with DEC 2004 matching enabled, keeping trailing SYNC_END intact."""
    if enabled is None:
        return payload
    want = BRACKETED_PASTE_ON if enabled else BRACKETED_PASTE_OFF
    if bracketed_paste_state(payload) is enabled:
        return payload
    if payload.endswith(SYNC_END):
        return payload[:-len(SYNC_END)] + want + SYNC_END
    return payload + want


def atomic_replay(data, max_bytes=RESYNC_REPLAY_MAX, bracketed_paste=None):
    """Wrap a bounded screen replay in one DEC 2026 synchronized reset+paint frame (zero flash in xterm.js)."""
    bp = bracketed_paste if bracketed_paste is not None else bracketed_paste_state(data)
    tail = strip_sync(clean_tail(data, max_bytes))
    return inject_bracketed_paste(SYNC_BEGIN + CLEAR_FULL + tail + SYNC_END, bp)


class BrowserStreamFilter:
    """Coalesce DEC 2026 synchronized frames and clear-screen repaints, and trim multi-MB TUI full-history
    redraws to one bounded tear-free atomic frame before sending to xterm.js.
    Normal small/non-TUI output passes straight through with zero added latency."""

    def __init__(self, trim_max=SYNC_TRIM_MAX, hold_max_s=SYNC_HOLD_MAX_S, clear_coalesce_s=CLEAR_COALESCE_S):
        self.trim_max = trim_max
        self.hold_max_s = hold_max_s
        self.clear_coalesce_s = clear_coalesce_s
        self.buf = bytearray()
        self.esc_carry = b""
        self.carry_since = 0.0
        self.in_sync = False
        self.has_clear = False
        self.in_clear_hide = False
        self.trimmed = False
        self.hold_since = 0.0
        self.bp_state = None
        self._bp_carry = b""

    def reset(self):
        self.buf.clear()
        self.esc_carry = b""
        self.carry_since = 0.0
        self.in_sync = False
        self.has_clear = False
        self.in_clear_hide = False
        self.trimmed = False
        self.hold_since = 0.0
        self.bp_state = None
        self._bp_carry = b""

    def _format_frame(self, raw, trimmed=False, has_clear=False, bp_state=None):
        if not raw:
            return []
        if trimmed or len(raw) > self.trim_max:
            bp = bp_state if bp_state is not None else bracketed_paste_state(raw)
            return [atomic_replay(raw, self.trim_max, bracketed_paste=bp)]
        if has_clear and len(raw) > 256:
            return [SYNC_BEGIN + strip_sync(raw) + SYNC_END]
        return [balance_sync(raw)]

    def _emit(self, include_carry=False):
        raw = bytes(self.buf)
        trimmed = self.trimmed
        has_clear = self.has_clear
        bp_state = self.bp_state
        carry = self.esc_carry if include_carry else b""
        self.buf.clear()
        self.in_sync = False
        self.has_clear = False
        self.in_clear_hide = False
        self.trimmed = False
        self.hold_since = 0.0
        self.bp_state = None
        if include_carry:
            self.esc_carry = b""
            self.carry_since = 0.0
            self._bp_carry = b""
        if carry:
            raw += carry
        return self._format_frame(raw, trimmed=trimmed, has_clear=has_clear, bp_state=bp_state)

    def flush(self):
        return self._emit(include_carry=True)

    def feed(self, chunk, now=None):
        """Process incoming PTY bytes; returns (frames_to_send, next_wait_timeout_s_or_None)."""
        if now is None:
            now = time.monotonic()
        if not chunk:
            return self.poll(now)
        if self.esc_carry:
            chunk = self.esc_carry + chunk
            self.esc_carry = b""
            self.carry_since = 0.0
        k = _trailing_esc_prefix_len(chunk)
        if k:
            self.esc_carry = chunk[-k:]
            self.carry_since = now
            chunk = chunk[:-k]
            if not chunk:
                if self.buf:
                    return self.poll(now)
                return [], _ESC_CARRY_HOLD_S
        # Fast path: plain non-sync/non-clear output (typing, streaming, cat) passes through with 0ms delay.
        if not self.buf and SYNC_BEGIN not in chunk and CLEAR_SCREEN not in chunk:
            return [chunk], (_ESC_CARRY_HOLD_S if self.esc_carry else None)
        if not self.hold_since:
            self.hold_since = now
        if CLEAR_SCREEN in chunk:
            self.has_clear = True
        bp_win = self._bp_carry + chunk
        bp = bracketed_paste_state(bp_win)
        if bp is not None:
            self.bp_state = bp
        self._bp_carry = bytes(bp_win[-7:])
        self.buf += chunk
        # Update frame-boundary state BEFORE trimming so markers near the front are never lost mid-burst.
        last_h = self.buf.rfind(SYNC_BEGIN)
        last_l = self.buf.rfind(SYNC_END)
        if last_h > last_l:
            self.in_sync = True
        elif last_l > last_h:
            self.in_sync = False
        if self.has_clear:
            lh = self.buf.rfind(CURSOR_HIDE)
            ls = self.buf.rfind(CURSOR_SHOW)
            if lh > ls:
                self.in_clear_hide = True
            elif ls > lh:
                self.in_clear_hide = False
        # When a chunk contains completed DEC 2026 frames followed by a partial trailing frame, emit the
        # completed prefix immediately instead of holding everything until hold_max_s expires.
        emitted = []
        if self.in_sync and not self.trimmed and not self.in_clear_hide and last_h > 0:
            prefix = bytes(self.buf[:last_h])
            if prefix.rfind(SYNC_BEGIN) <= prefix.rfind(SYNC_END):
                prefix_clear = CLEAR_SCREEN in prefix
                if not (prefix_clear and len(prefix) < 4096):
                    emitted = self._format_frame(prefix, trimmed=False, has_clear=prefix_clear)
                    del self.buf[:last_h]
                    self.has_clear = CLEAR_SCREEN in self.buf
                    self.hold_since = now
        # Keep memory bounded while draining a multi-MB full-history TUI repaint frame.
        if len(self.buf) > 2 * self.trim_max:
            self.buf[:] = clean_tail(self.buf, self.trim_max)
            self.trimmed = True
        frames, wait_s = self.poll(now)
        if emitted:
            frames = emitted + frames
        return frames, wait_s

    def poll(self, now=None):
        """Check whether buffered bytes can flush now or should wait for the frame end / coalesce window."""
        if now is None:
            now = time.monotonic()
        if not self.buf:
            if self.esc_carry:
                rem = _ESC_CARRY_HOLD_S - (now - self.carry_since)
                if rem > 0:
                    return [], rem
                carry = self.esc_carry
                self.esc_carry = b""
                self.carry_since = 0.0
                return [carry], None
            return [], None
        elapsed = now - self.hold_since
        if self.in_sync:
            rem = self.hold_max_s - elapsed
            if rem > 0:
                return [], rem
            return self._emit(), (_ESC_CARRY_HOLD_S if self.esc_carry else None)
        if self.has_clear:
            # Coalesce \x1b[2J with an immediate follow-up repaint (e.g. agy's 2J + footer + history redraw)
            # so xterm.js never flashes blank between the clear and the repaint.
            if self.in_clear_hide and elapsed < self.hold_max_s:
                return [], self.hold_max_s - elapsed
            if len(self.buf) < 4096 and elapsed < self.clear_coalesce_s:
                return [], self.clear_coalesce_s - elapsed
        return self._emit(), (_ESC_CARRY_HOLD_S if self.esc_carry else None)


def delivery_settings(store):
    """Push-delivery settings from store ('delivery'), merged with DELIVERY_DEFAULTS."""
    cfg = dict(DELIVERY_DEFAULTS)
    cfg.update(store.setting("delivery", {}) or {})
    return cfg


def can_push_now(store, agent, oldest_age):
    """Whether a waiting batch may be typed into this busy terminal right now (docs/DELIVERY-PUSH.md §1a, §2)."""
    if agent["provider"] not in PUSH_PROVIDERS:
        return False
    cfg = delivery_settings(store)
    aid = agent["id"]
    only = set(cfg.get("push_only") or ())
    off = set(cfg.get("push_off") or ())
    if only:
        if aid in only:
            return True
        return bool(cfg.get("push")) and oldest_age >= PUSH_CEILING_S
    if not cfg.get("push"):
        return False
    if aid in off:
        return oldest_age >= PUSH_CEILING_S
    return True


def cli_size(pid):
    """(cols, rows) of the CLI's own terminal, or None. Read from the pty it has as stdin."""
    try:
        fd = os.open(f"/proc/{int(pid)}/fd/0", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except (OSError, TypeError, ValueError):
        return None
    try:
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
    except OSError:
        return None
    finally:
        os.close(fd)
    return (cols, rows) if cols > 1 and rows > 1 else None
EXIT_WAIT_S = 30
REATTACH_FIRST_S = 5


PROVIDERS = ("claude", "codex", "gemini", "hermes", "antigravity", "api", "shell")
SB_BIN = os.path.join(ROOT, "bin")


def cli_bin(provider):
    if provider == "antigravity":
        return os.environ.get("SB_ANTIGRAVITY_BIN") or "agy"
    return os.environ.get(f"SB_{provider.upper()}_BIN") or provider


def is_fable(model):
    return "fable" in (model or "").lower()


def has_history(agent):
    sid = agent.get("session_id")
    if not sid:
        return False
    return bool(discovery.transcript_path(agent["provider"], sid, agent.get("account")))


def claude_project_slug(cwd):
    """Claude Code's folder name for a working directory under <config dir>/projects (every other character
    becomes '-'); it derives it from the real path, since that is what getcwd() reports to the process."""
    return re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(cwd))


def launch_cwd(agent):
    """Where an agent's CLI starts: the real path of its cwd. A cwd reached through a symlink (~/proj ->
    ~/work/proj) makes Claude Code treat every edit as leaving the working directory."""
    return os.path.realpath(agent.get("cwd") or os.path.expanduser("~"))


def extra_dirs(agent):
    """--add-dir list for a Claude agent: its cwd as spelled, when that is a symlink to where the CLI starts."""
    cwd = agent.get("cwd") or os.path.expanduser("~")
    return [cwd] if cwd != launch_cwd(agent) else []


def memory_dir(agent):
    """An agent's auto-memory folder, with no symlink anywhere in the path. Every account dir links projects/ into
    ~/.claude/projects, and Claude Code treats everything under a .claude* folder as a sensitive file, asking every
    time; --add-dir and allow rules do not change that. Its one exemption is its own memory folder, and that does not
    match through the symlink, so each memory write stopped the agent at a prompt until the owner came back. Claude Code
    names the folder after the main checkout of the git repository (worktrees and subfolders share it)."""
    if agent.get("ghost"):  # an empty folder of its own, erased with it: never the project's memory
        from . import ghost
        os.makedirs(ghost.memdir(agent), mode=0o700, exist_ok=True)
        return ghost.memdir(agent)
    real = launch_cwd(agent)
    cfg = agent_config_dir(agent)
    try:
        common = subprocess.run(["git", "-C", real, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        common = ""
    root = os.path.dirname(common) if common.endswith("/.git") else real
    return os.path.join(os.path.realpath(os.path.join(cfg, "projects")), claude_project_slug(root), "memory")


def outside_rules(agent):
    """Allow rules for files outside the agent's folder, when the owner opened its project (sb outside): Read(//**)
    covers Read/Grep/Glob anywhere, Edit(//**) every file-writing tool (restricted to project lead only)."""
    o = shared.agent_outside(agent)
    return (["Read(//**)"] if o.get("read") else []) + (["Edit(//**)"] if o.get("write") else [])


def file_flags(agent):
    """What lets a Claude agent write its own files without asking, and reach outside its folder when the owner
    allowed it. --add-dir is variadic, so these go right before the note and nothing positional can ever land in it."""
    settings = {"autoMemoryDirectory": memory_dir(agent)}
    allow = outside_rules(agent)
    if allow:
        settings["permissions"] = {"allow": allow}
    return ["--settings", json.dumps(settings)] + [x for d in extra_dirs(agent) for x in ("--add-dir", d)]


def agent_config_dir(agent):
    """The config folder a Claude agent runs on: its endpoint's own home, else its account's."""
    e = discovery.endpoint(agent)
    return e["home"] if e else claude_config_dir(agent.get("account"))


def claude_config_dir(account):
    return discovery.account_env(account, "claude").get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def _trusts(cfg_dir, folder):
    """Whether the Claude account at cfg_dir has accepted the trust dialog for folder (None: no config at all)."""
    try:
        with open(os.path.join(cfg_dir, ".claude.json")) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    proj = (cfg.get("projects") or {}).get(folder) or {}
    return bool(proj.get("hasTrustDialogAccepted"))


def seed_trust(agent):
    """Carry the owner's folder trust to the account a Claude agent starts on. Claude Code asks "do you trust this
    folder?" once per account dir; an account handoff (one account at its limit -> another) relaunches the same session on
    a dir that never saw the folder, and the CLI sits on that dialog until the owner finds it, with its queue held.
    The owner already answered for the folder on another of their accounts, so the answer is copied: only
    hasTrustDialogAccepted, only into an account that has a config file (a never-used account still onboards), and
    only when some other account trusts it. Returns the account the trust was copied from, or None."""
    if agent.get("provider") != "claude":
        return None
    folder = launch_cwd(agent)
    if discovery.endpoint(agent):  # its own home is prepared at launch (discovery.endpoint_home)
        return None
    target = claude_config_dir(agent.get("account"))
    if _trusts(target, folder) is not False:
        return None
    donor = None
    for a in discovery.accounts():
        if a["kind"] == "claude" and a["name"] != agent.get("account") and _trusts(a["config_dir"] or os.path.expanduser("~/.claude"), folder):
            donor = a["name"]
            break
    if not donor:
        return None
    path = os.path.join(target, ".claude.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
        cfg.setdefault("projects", {}).setdefault(folder, {})["hasTrustDialogAccepted"] = True
        tmp = path + ".sb-tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
    except (OSError, ValueError):
        return None
    return donor


def launch_argv(agent, *, store=None, use=None):
    """The interactive command line for an agent: resume its session if it has one on disk, else start it."""
    if agent["provider"] == "shell":
        return [os.environ.get("SB_SHELL_BIN") or os.environ.get("SHELL") or "/bin/bash", "-l"]
    if agent["provider"] == "api":  # the built-in agent for OpenAI-compatible endpoints
        argv = [sys.executable, "-m", "switchboard.agent"]
        if agent.get("session_id"):
            argv += ["--resume" if has_history(agent) else "--session-id", agent["session_id"]]
        if agent.get("model"):
            argv += ["--model", agent["model"]]
        if agent.get("permission_mode") in ("auto", "bypassPermissions"):
            argv += ["--auto"]
        return argv + ["--append-system-prompt", shared.launch_note(agent)]
    if agent["provider"] == "hermes":  # the note travels in HERMES_EPHEMERAL_SYSTEM_PROMPT (launch_env)
        argv = [cli_bin("hermes"), "chat"] + (["--resume", agent["session_id"]] if agent.get("session_id") else [])
        if agent.get("model"):
            argv += ["-m", agent["model"]]
        if agent.get("effort"):
            argv += ["--reasoning", agent["effort"]]
        if agent.get("permission_mode") in ("auto", "bypassPermissions"):
            argv += ["--yolo"]
        return argv
    if agent["provider"] == "gemini":
        argv = [cli_bin("gemini")]
        if agent.get("model"):
            argv += ["--model", agent["model"]]
        if agent.get("permission_mode") in ("auto", "bypassPermissions"):
            argv += ["--yolo"]
        return argv
    exe = cli_bin(agent["provider"])
    src = fork_source(agent)
    note = shared.launch_note(agent)
    if agent["provider"] == "claude":
        argv = [exe]
        if agent.get("session_id"):
            if src and not has_history(agent):  # first launch of a summoned fork: copy the source conversation
                argv += ["--resume", src, "--fork-session", "--session-id", agent["session_id"]]
            else:
                argv += ["--resume" if has_history(agent) else "--session-id", agent["session_id"]]
        if agent.get("model"):
            argv += ["--model", agent["model"]]
        if agent.get("permission_mode"):
            argv += ["--permission-mode", agent["permission_mode"]]
        if agent.get("effort"):
            argv += ["--effort", agent["effort"]]
        return argv + file_flags(agent) + ["--append-system-prompt", note]
    if agent["provider"] == "antigravity":  # no system-prompt flag: a new conversation opens with the note (-i)
        from . import antigravity, barrier, handoff
        antigravity.trust(agent["cwd"])  # else the CLI opens on a trust question
        pid = agent.get("project") or "unsorted"
        out = shared.agent_outside(agent)
        allow_out = bool((barrier.unlimited(pid) and out["is_lead"]) or out.get("read") or out.get("write") or shared.read_grants(pid))
        use_cred, _ = handoff.extra_usage_effective(store, agent, use=use)
        argv = [exe, "--dangerously-skip-permissions",
                "--settings", json.dumps(antigravity.session_settings(allow_out, use_credits=use_cred), separators=(",", ":"))]
        argv += ["--conversation", agent["session_id"]] if has_history(agent) else ["-i", note]
        if agent.get("model"):
            argv += ["--model", antigravity.model_arg(agent["model"], exe)]  # the label: a bare slug can ask for xhigh
        if agent.get("effort"):
            argv += ["--effort", agent["effort"]]
        return argv
    if agent.get("session_id"):
        argv = [exe, "resume", agent["session_id"]]
    else:
        argv = [exe] + (["fork", src] if src else [])  # the fork's own thread id is found once it starts
    if agent.get("model"):
        argv += ["--model", agent["model"]]
    # inline, not full screen: in its alternate screen Codex keeps no scrollback, so its tab could not scroll
    argv.append("--no-alt-screen")
    # Lead-only outside-write invariant: non-lead Codex agents run under Linux kernel workspace-write sandbox.
    out = shared.agent_outside(agent)
    if out["is_lead"]:
        argv.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        argv += ["--sandbox", "workspace-write", "--ask-for-approval", "never",
                 "-c", "sandbox_workspace_write.network_access=true"]
    # suppress startup version-update menu (Update now / Skip) so fresh Codex sessions & blind helpers never block
    return argv + ["-c", "developer_instructions=" + json.dumps(note), "-c", "check_for_update_on_startup=false"]


def fork_source(agent):
    """Session id a summoned side agent forks from (only its first launch uses it)."""
    try:
        return (json.loads(agent.get("fork_from") or "null") or {}).get("session")
    except (ValueError, AttributeError):
        return None


def hub_url():
    """The hub this process serves: `sb` inside its agents must reach this hub, never the live one from a test hub."""
    return f"http://127.0.0.1:{os.environ.get('SB_PORT', '8802')}"


AGENT_THREAD_DEFAULTS = {
    "OMP_NUM_THREADS": "2",
    "OPENBLAS_NUM_THREADS": "2",
    "MKL_NUM_THREADS": "2",
    "NUMEXPR_NUM_THREADS": "2",
    "BLIS_NUM_THREADS": "2",
    "VECLIB_MAXIMUM_THREADS": "2",
    "TORCH_NUM_THREADS": "2",
    "RAYON_NUM_THREADS": "2",
    "CMAKE_BUILD_PARALLEL_LEVEL": "2",
}


def launch_env(agent):
    env = discovery.account_env(agent["account"], agent["provider"]) if agent["provider"] != "shell" else dict(os.environ)
    for k in list(env):  # markers from a parent Claude session would turn off transcript saving
        if k.startswith(("TMUX", "SB_", "CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")) and \
                not k.startswith("SB_API_"):  # SB_API_*: the built-in agent's endpoint, from the account
            env.pop(k, None)
    env.update(SB_AGENT=agent["id"] if agent["provider"] != "shell" else "owner", TERM="xterm-256color",
               COLORTERM="truecolor", SB_HUB=hub_url(), PATH=SB_BIN + os.pathsep + env.get("PATH", ""))
    if agent["provider"] != "shell":
        env.update(AGENT_THREAD_DEFAULTS)
    if agent["provider"] == "api":  # the built-in agent writes its transcript under the hub's state dir
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["SB_STATE"] = STATE
    if agent["provider"] == "hermes":  # Hermes' --append-system-prompt: sent with every call, never stored
        env["HERMES_EPHEMERAL_SYSTEM_PROMPT"] = shared.launch_note(agent)
    env.update(discovery.endpoint_env(agent, launch_cwd(agent)))
    return env


def processes_with(needle):
    """[(pid, cmdline)] of live processes whose command line mentions needle."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            cmd = open(f"/proc/{d}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if needle in cmd and "switchboard.ptyholder" not in cmd:
            out.append((int(d), cmd.strip()))
    return out


# A running turn: nothing can be typed in until it ends.
TURN_MARKERS = [
    (re.compile(r"esc to interrupt", re.I), "a turn is running"),
    (re.compile(r"\bWorking\b.*\(\d+s", re.I), "codex is working"),
    (re.compile(r"esc to cancel", re.I), "gemini is working"),
    (re.compile(r"enter interrupt\b|type to redirect this turn", re.I), "hermes is working"),
    (re.compile(r"^\s*Press up to edit queued messages\s*$|\(alt\+m to send immediately\)|"
                r"Thinking\.\.\. \(Enter/Esc to cancel\)", re.I | re.M), "antigravity is working"),
]
# Background work under an idle composer: a message may be typed in, but exiting the CLI would kill it.
BACKGROUND_MARKERS = [
    (re.compile(r"Waiting for \d+ background", re.I), "waiting on background agents"),  # its turn is over: it can type
    (re.compile(r"\b\d+\s+shells?\b", re.I), "background shells are running"),
    (re.compile(r"\b\d+\s+(background\s+)?(tasks?|monitors?)\b", re.I), "background tasks are running"),
    (re.compile(r"^\s*[◯◐●]\s+\S+.*\d+\s*[ms]\b.*tokens", re.M), "subagents are running"),
    (re.compile(r"^\s*●\s*\[\d{1,2}:\d\d:\d\d\]\s.*\brunning\s*$", re.M), "background commands are running"),
]
BUSY_MARKERS = TURN_MARKERS + BACKGROUND_MARKERS
PLACEHOLDERS = re.compile(r"^(Try \"|Ask Codex|Implement \{|Find and fix|Explain this|Summarize|Write tests|"
                          r"Type your message)")


def composer_text(screen):
    """Text sitting in the CLI's input box (Claude '❯ ' / Codex '› ' or '» ' / Gemini '> ' prompt line), '' if empty."""
    lines = [l for l in screen.splitlines() if l.strip()]
    for line in reversed(lines[-12:]):
        m = re.match(r"^\s*[❯›»>]\s?(.*)$", line)
        if m:
            text = m.group(1).strip()
            return "" if PLACEHOLDERS.match(text) else text  # a placeholder hint is not typed text
    return ""


class Term:
    def __init__(self, aid, state):
        self.aid = aid
        self.state = state
        self.provider = None
        self._sig, self._since = None, time.time()  # what view() last said and since when
        self.sock = None
        self.lock = threading.RLock()
        self._screen_lock = threading.RLock()
        self.screen = Screen(120, 40)
        self.buf = bytearray()
        self.listeners = set()
        self.last_viewed = 0.0
        self.last_output = 0.0
        self.last_owner_input = 0.0
        self.alive = True
        self.exit_code = None
        self.size = (120, 40)
        self._size_known = False
        self._redraw_gen = 0
        self.bracketed_paste = None
        self._bp_carry = b""
        self._screen_pending = bytearray()
        self._screen_reset = False
        self._text_cache = None
        self._view_cache = None
        self._dialog_cache = None

    def update_bracketed_paste(self, data, is_initial=False):
        """Track DEC 2004 bracketed paste mode across live PTY chunks and initial scrollback."""
        if data:
            win = self._bp_carry + data
            st = bracketed_paste_state(win)
            if st is not None:
                self.bracketed_paste = st
            self._bp_carry = bytes(win[-7:])
        if is_initial and self.bracketed_paste is None and self.provider in BRACKETED_PASTE_CLIS:
            self.bracketed_paste = True

    def _queue_screen(self, payload):
        """Buffer raw PTY bytes for lazy vtscreen parsing so _reader never stalls on multi-MB redraws."""
        self._screen_pending += payload
        if len(self._screen_pending) > SCREEN_MAX_PENDING:
            self._screen_pending[:] = clean_tail(self._screen_pending, SCREEN_MAX_PENDING)
            self._screen_reset = True

    def _flush_screen(self):
        """Drain buffered PTY bytes into vtscreen under _screen_lock without holding self.lock during feed()."""
        with self.lock:
            if not self._screen_pending:
                return
            data = bytes(self._screen_pending)
            self._screen_pending.clear()
            reset = self._screen_reset
            self._screen_reset = False
            size = self.size
        if reset:
            self.screen = Screen(*size)
        self.screen.feed(data)

    def send(self, kind, payload):
        with self.lock:
            if not self.sock:
                raise ConnectionError("terminal not connected")
            self.sock.sendall(frame(kind, payload))

    def write(self, data):
        self.send(b"i", data.encode() if isinstance(data, str) else data)

    def resize(self, cols, rows, _bounce=False):
        cols, rows = max(20, min(int(cols), 500)), max(5, min(int(rows), 300))
        with self._screen_lock:
            with self.lock:
                if not _bounce:
                    self._redraw_gen += 1
                if self._size_known and (cols, rows) == self.size:
                    return
                self.size = (cols, rows)
                self._size_known = True
            self._flush_screen()
            self.screen.resize(cols, rows)
        self.send(b"r", json.dumps({"cols": cols, "rows": rows}).encode())

    def redraw(self, cols=None, rows=None):
        """Force the CLI to repaint its viewport via a TIOCSWINSZ bounce without sending any keystrokes."""
        with self.lock:
            cur_cols, cur_rows = self.size
            self._redraw_gen += 1
            gen = self._redraw_gen
        cols = max(20, min(int(cols or cur_cols), 500))
        rows = max(5, min(int(rows or cur_rows), 300))
        bounce_rows = rows - 1 if rows > 5 else rows + 1
        self.resize(cols, bounce_rows, _bounce=True)

        def _restore():
            time.sleep(0.05)
            with self.lock:
                if self._redraw_gen != gen:
                    return
            try:
                self.resize(cols, rows, _bounce=True)
            except (OSError, ConnectionError):
                pass

        threading.Thread(target=_restore, daemon=True).start()

    def signal(self, sig):
        self.send(b"k", str(int(sig)).encode())

    # ---- screen reading ----
    def text(self):
        with self._screen_lock:
            self._flush_screen()
            key = (id(self.screen), self.screen.rev)
            c = self._text_cache
            if c is not None and c[0] == key:
                return c[1]
            txt = "\n".join(self.screen.lines(dim=False))
            self._text_cache = (key, txt)
            return txt

    def _composer(self):
        """(screen lines, index of the composer line or None). Gemini draws its composer in a box: "│ > text │"."""
        lines = [re.sub(r"^\s*[│┃]\s?(.*?)\s*[│┃]?\s*$", r"\1", l) for l in self.text().splitlines()]
        if self.provider == "antigravity":  # Antigravity: '>' at column 0
            return lines, max((i for i, l in enumerate(lines) if re.match(r"^>(\s|$)", l)), default=None)
        # Claude '❯', Codex '›' (0.166 and later: '»'), Gemini '>'
        return lines, max((i for i, l in enumerate(lines) if re.match(r"^\s*[❯›»]\s?", l) or re.match(r"^\s*>\s", l)),
                          default=None)

    def composer_tail(self):
        """Lines right around the composer (same 6-line window view() uses), so scrollback never matches."""
        lines, idx = self._composer()
        if idx is None:
            return ""
        return "\n".join(lines[max(0, idx - 6):idx + 4])

    def view(self):
        """(ready, busy, composer text) from the mirrored screen. busy = a turn is running; background shells and
        monitors under an idle composer do not count (a message can be typed in), see background()."""
        with self._screen_lock:
            self._flush_screen()
            key = (id(self.screen), self.screen.rev, self.screen.title, self.provider)
            c = self._view_cache
            if c is not None and c[0] == key:
                return c[1]
            title = self.screen.title
            if title.startswith("sb:") and title != "sb:idle":  # the built-in agent says when it is working
                res = (True, True, "")
            else:
                lines, idx = self._composer()
                if idx is None:
                    res = (False, False, "")
                else:
                    tail = "\n".join(lines[max(0, idx - 6):])
                    busy = any(rx.search(tail) for rx, _ in TURN_MARKERS)
                    if self.provider == "antigravity" and busy:
                        below = [l.strip() for l in lines[idx + 1:] if l.strip()]
                        above = "\n".join(lines[max(0, idx - 6):idx])
                        if below and below[-1] == "? for shortcuts" and "(alt+m to send immediately)" not in above.lower():
                            busy = False  # idle footer won over any stale scrollback line above it
                    comp = composer_text(lines[idx])
                    if comp and self.provider == "hermes":  # Hermes greys a suggestion in after the cursor of an empty composer
                        y, x = self.screen.cursor
                        if y == idx and x <= len(lines[idx]) - len(lines[idx].lstrip()) + 2:
                            comp = ""
                    if comp:
                        # Capture wrapped continuation lines below the prompt so typing on line 2+ updates comp and
                        # resets steady_for() on every keystroke instead of looking stuck on an unchanged line 1.
                        parts = [comp]
                        for cont in lines[idx + 1:idx + 13]:
                            stripped = cont.strip()
                            if not stripped or self.BOX.search(cont) or _COMPOSER_STOP_RE.search(cont):
                                break
                            if any(rx.search(cont) for rx, _ in TURN_MARKERS):
                                break
                            parts.append(stripped)
                        comp = "\n".join(parts)
                    res = (True, busy, comp)
            self._view_cache = (key, res)
            return res

    def note_owner_input(self, data=None):
        """Record live owner keyboard/paste activity so delivery never treats an active typist as idle."""
        if data is not None and not is_owner_keystroke(data):
            return
        ts = time.time()
        self.last_owner_input = ts
        self._since = ts

    def steady_for(self):
        """Seconds the screen's (ready, busy, composer) reading has stayed the same. A footer clock or spinner that
        repaints all the time does not reset it; typing, a new turn or a prompt does."""
        v = self.view()
        now_t = time.time()
        if v != self._sig:
            self._sig, self._since = v, now_t
        since = max(self._since, self.last_owner_input)
        return max(0.0, now_t - since)

    def dialog(self):
        """What the CLI is asking, if a choice is open right now: the selected line is a numbered option
        ("❯ 1. Yes, I trust this folder") or the footer says Enter to confirm / Esc to cancel. Only the lines around
        that choice name it, so old text in the scrollback never looks like a dialog."""
        with self._screen_lock:
            self._flush_screen()
            key = (id(self.screen), self.screen.rev, self.provider)
            c = self._dialog_cache
            if c is not None and c[0] == key:
                return c[1]
            lines, idx = self._composer()
            tail = [l for l in lines if l.strip()][-6:]
            footer = any(re.search(r"Enter to (confirm|select)\s*·\s*Esc to (cancel|exit)|Navigate\s*·\s*enter Confirm", l, re.I)
                         for l in tail)
            menu = idx is not None and re.match(r"^\s*[❯›»]\s*\d+\.\s", lines[idx])
            if not menu and not footer:
                res = None
            else:
                near = "\n".join(lines[max(0, idx - 15):idx + 6] if idx is not None else tail)
                res = next((why for rx, why in Terminals.WAITING if rx.search(near)), "has a choice open")
            self._dialog_cache = (key, res)
            return res

    BOX = re.compile(r"[─│╭╮╰╯┌┐└┘├┤═║]")

    def choices(self):
        """The open dialog as {"question", "options", "selected"}, or None. The marker line and its siblings are the
        options: numbered ones ("❯ 1. Yes", "  2. Yes, and don't ask again") or plain ones two columns in under the
        marker ("❯ No, exit", "  Yes, I trust this folder"); a deeper-indented line continues the option above it.
        The non-blank lines just above, up to a box edge, are the question. For the inbox: shown there, answered
        with choose()."""
        if not self.dialog():
            return None
        lines, idx = self._composer()
        mark = re.match(r"^(\s*)[❯›»]\s?(.*)$", lines[idx])
        if not mark:
            return None
        col = len(mark.group(1))
        numbered = bool(re.match(r"\s*\d+\.\s+", mark.group(2)))

        def role(i):  # "opt" starts an option, "more" continues one, None ends the block
            l = lines[i]
            if not l.strip() or self.BOX.search(l) or re.search(r"Enter to (confirm|select)", l, re.I):
                return None
            if re.match(r"^\s*[❯›»]\s?", l):
                return "opt" if (not numbered or re.match(r"^\s*[❯›»]\s*\d+\.\s+", l)) else None
            indent = len(l) - len(l.lstrip())
            if indent <= col:
                return None
            if numbered:
                return "opt" if re.match(r"^\s*\d+\.\s+", l) else "more"
            return "opt" if indent == col + 2 else "more"

        top = idx
        while top > 0 and role(top - 1):
            top -= 1
        end = idx
        while end + 1 < len(lines) and role(end + 1):
            end += 1
        options, selected = [], None
        for i in range(top, end + 1):
            label = re.sub(r"^\s*[❯›»]\s?", "", lines[i])
            if role(i) == "opt":
                if numbered:
                    label = re.sub(r"^\s*\d+\.\s+", "", label)
                if i == idx:
                    selected = len(options)
                options.append(label.strip())
            elif options:
                options[-1] = (options[-1] + " " + label.strip()).strip()
        if not options or selected is None:
            return None
        q = []
        i = top - 1
        while i >= 0 and not lines[i].strip():  # the question may sit above an empty line
            i -= 1
        while i >= 0 and len(q) < 3 and lines[i].strip() and not self.BOX.search(lines[i]):
            q.insert(0, lines[i].strip())
            i -= 1
        for l in reversed(lines[max(0, top - 15):top]):  # the question itself beats a preview's last lines
            if re.search(r"Do you want to|Would you like to|trust (this folder|the files)", l, re.I):
                q = [l.strip()]
                break
        return {"question": " ".join(q)[:300], "options": options, "selected": selected}

    def choose(self, k):
        """Answer the open dialog with option k: arrow keys move the marker there (checked on the mirrored screen
        after each step), then Enter. False when the dialog went away or the marker would not move."""
        for _ in range(16):
            ch = self.choices()
            if not ch or k >= len(ch["options"]):
                return False
            if ch["selected"] == k:
                self.write("\r")
                return True
            self.write("\x1b[B" if k > ch["selected"] else "\x1b[A")
            time.sleep(0.25)
        return False

    def background(self):
        """True if the footer shows background shells, monitors or subagents, which exiting the CLI would end."""
        lines, idx = self._composer()
        tail = "\n".join(lines[max(0, idx - 4):] if idx is not None else lines[-12:])
        return any(rx.search(tail) for rx, _ in BACKGROUND_MARKERS)


class Terminals:
    def __init__(self, store):
        self.s = store
        self.terms = {}
        self.lock = threading.RLock()
        self.switching = {}  # aid -> {to, note}
        self.interrupted = {}  # aid -> when an Esc was sent so a batch could land (cleared when it is typed)
        self.last_esc = {}  # aid -> when the last such Esc was sent
        self.reattached = {}  # aid -> recent quiet reattach times
        self.pruned = 0.0
        self.on_page = None  # hub callback(aid, text, idem): an agent stuck at rest (stuck.py)
        self.stuck = {}  # aid -> what stuck.py last judged
        self.hub = None  # set by the hub: claims.check_reply reads jobs through it
        self.on_waiting = None  # hub callback(aid, waiting, why): a prompt only the owner can answer
        self.before_launch = None  # hub callback(agent) -> account to start on (account handoff)
        self.before_deliver = None  # hub callback(agent) -> True while it moves to another account first
        self.after_switch = None  # hub callback(aid, old, new, limit_hit) once relaunched on another account
        self.on_reply = None  # hub callback(agent, message, reply) when a typed message is answered
        self.waiting = {}
        self.launched_at = {}
        self.retried_enter = {}  # turn_id -> ts of the one extra Enter before failing an unaccepted push
        self._procs_cache = (0.0, [])
        self._session_probe = {}  # aid -> (last_output, checked_at) for unclaimed codex/hermes/agy terminals
        self._confirm_checked = {}  # message id -> (path, size, mtime_ns) last read with no reply >= since
        # agents the owner stopped: opening their terminal shows the scrollback and a Start button instead of
        # launching the CLI again (which made Stop look like it did nothing). Cleared by any launch.
        self.held = set(self.s.setting("held_terminals", []) or [])
        self.healed = {}  # aid -> when it was relaunched past a trust dialog (once an hour at most)
        os.makedirs(PTY_DIR, mode=0o700, exist_ok=True)

    def hold(self, aid, on=True):
        with self.lock:
            if on:
                self.held.add(aid)
            else:
                self.held.discard(aid)
            self.s.set_setting("held_terminals", sorted(self.held))

    def paths(self, aid):
        b = os.path.join(PTY_DIR, aid)
        return {"sock": b + ".sock", "log": b + ".log", "state": b + ".json", "spec": b + ".spec.json"}

    # ---------- lifecycle ----------
    def reattach_all(self):
        """After a hub restart: reconnect to every holder that is still running."""
        for name in os.listdir(PTY_DIR):
            if name.endswith(".json") and not name.endswith(".spec.json"):
                aid = name[:-5]
                try:
                    st = json.load(open(os.path.join(PTY_DIR, name)))
                except (OSError, ValueError):
                    continue
                if "exit_code" not in st and discovery.pid_alive(st.get("holder_pid")):
                    try:
                        self._connect(aid)
                    except OSError:
                        pass

    def running(self, aid):
        t = self.terms.get(aid)
        return bool(t and t.alive)

    def term(self, aid):
        t = self.terms.get(aid)
        return t if t and t.alive else None

    def _connect(self, aid, quiet=False):
        p = self.paths(aid)
        with open(p["state"]) as f:
            st = json.load(f)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        sock.connect(p["sock"])
        t = Term(aid, st)
        t.sock = sock
        t.quiet = quiet  # a reattach: the scrollback rebuilds our screen; listeners with overlap only get the delta
        t.provider = (self.s.agent(aid) or {}).get("provider")
        if isinstance(st.get("bracketed_paste"), bool):
            t.bracketed_paste = st["bracketed_paste"]
        # mirror at the CLI's real size: a relaunch keeps the old size and a reattached CLI has whatever the browser
        # set; a 120x40 mirror of a 227x71 screen wraps every line and hides both the footer and the composer
        old = self.terms.get(aid)
        if t.bracketed_paste is None and old and old.bracketed_paste is not None:
            t.bracketed_paste = old.bracketed_paste
        size = cli_size(st.get("pid")) or (old.size if old else None)
        if size:
            t.size, t.screen = size, Screen(*size)
            t._size_known = True
        with self.lock:
            old = self.terms.get(aid)
            if old:
                with old.lock:
                    t.listeners = old.listeners
                    t._pre_reattach_listeners = set(old.listeners) if quiet else set()
                    t._reattach_tail = bytes(old.buf[-2048:]) if (quiet and len(old.buf) >= 64) else b""
            else:
                t._pre_reattach_listeners = set()
                t._reattach_tail = b""
            self.terms[aid] = t
        threading.Thread(target=self._reader, args=(t,), daemon=True).start()
        return t

    def _reader(self, t):
        fr = FrameReader()
        seen_output = False
        try:
            while True:
                data = t.sock.recv(262144)
                if not data:
                    break
                for kind, payload in fr.feed(data):
                    if kind == b"h":
                        try:
                            hst = json.loads(payload)
                            if isinstance(hst.get("bracketed_paste"), bool):
                                with t.lock:
                                    t.bracketed_paste = hst["bracketed_paste"]
                        except (ValueError, TypeError):
                            pass
                    elif kind == b"o":
                        with t.lock:
                            t.buf += payload
                            if len(t.buf) > KEEP:
                                del t.buf[:len(t.buf) - KEEP]
                            t.update_bracketed_paste(payload, is_initial=not seen_output)
                            seen_output = True
                            t._queue_screen(payload)
                            t.last_output = time.time()
                            if getattr(t, "quiet", False):
                                t.quiet = False
                                tail = getattr(t, "_reattach_tail", b"")
                                pre = getattr(t, "_pre_reattach_listeners", set())
                                t._reattach_tail = b""
                                t._pre_reattach_listeners = set()
                                pos = payload.rfind(tail) if tail else -1
                                if pos >= 0:
                                    delta = payload[pos + len(tail):]
                                    for fn in list(t.listeners):
                                        if fn in pre:
                                            if delta:
                                                fn("o", delta)
                                        else:
                                            fn("resync", None)
                                else:
                                    for fn in list(t.listeners):
                                        fn("resync", None)
                                continue
                            for fn in list(t.listeners):
                                fn("o", payload)
                    elif kind == b"x":
                        t.exit_code = int(payload or b"0")
        except OSError:
            pass
        if t.exit_code is None and self.terms.get(t.aid) is t and self._reattach_quietly(t):
            return
        self._exited(t)

    def _exited(self, t):
        with t.lock:
            t.alive = False
            for fn in list(t.listeners):
                fn("x", t.exit_code)
        self.s.event(t.aid, "system", f"CLI exited (code {t.exit_code})")
        self.s.set_agent(t.aid, state="idle", last_activity=now())

    def _reattach_quietly(self, t, later=False):
        """The holder hung up on us but the CLI runs on (we fell too far behind): connect again. Our screen is rebuilt
        from the holder's scrollback; open browsers are told to reconnect for the same full replay, so none is left
        with a gap. Past three times a minute, keep trying with backoff and show "reconnecting", never "exited",
        while the holder lives."""
        if not discovery.pid_alive(t.state.get("holder_pid")):
            return False
        recent = [x for x in self.reattached.get(t.aid, []) if time.time() - x < 60]
        if len(recent) >= 3 and not later:
            t.reconnecting = True
            threading.Thread(target=self._reattach_later, args=(t,), daemon=True).start()
            return True
        self.reattached[t.aid] = recent + [time.time()]
        try:
            self._connect(t.aid, quiet=True)
        except OSError:
            if later:
                return False
            t.reconnecting = True
            threading.Thread(target=self._reattach_later, args=(t,), daemon=True).start()
            return True
        t.alive = False  # the new connection's reader tells open browsers to reconnect once it has the scrollback
        self.s.event(t.aid, "system", "reattached to its terminal after falling behind")
        return True

    def _reattach_later(self, t):
        delay = REATTACH_FIRST_S
        while self.terms.get(t.aid) is t and discovery.pid_alive(t.state.get("holder_pid")):
            time.sleep(delay)
            if self.terms.get(t.aid) is not t:
                return
            if self._reattach_quietly(t, later=True):
                return
            delay = min(delay * 2, 60)
        if self.terms.get(t.aid) is t:  # the holder is gone: now the CLI really has exited
            self._exited(t)

    def launch_block(self, agent):
        """Why this agent's CLI must not be started now, or None."""
        if agent.get("role") == "desk":
            return "the Switchboard chat runs headless; it has no terminal"
        if agent["provider"] not in PROVIDERS:
            return f"unknown provider {agent['provider']}"
        if provider_ban.is_banned(agent["provider"], self.s):
            return provider_ban.ban_message(agent["provider"], action="terminal launch", model=agent.get("model"))
        if agent.get("model") and provider_ban.is_banned_model(agent.get("model"), self.s):
            return provider_ban.ban_message(agent["provider"], action="terminal launch", model=agent.get("model"))
        from . import autopilot
        if autopilot.credit_blocked(self.s, agent):
            return "Credit Guard active: usage credits reserved for allowed agents"
        if self.running(agent["id"]):
            return None
        turn = self.s.one("SELECT turn_id FROM messages WHERE to_agent=? AND state='delivering' AND turn_id IS NOT NULL "
                          "AND turn_id NOT LIKE 'pty-%' LIMIT 1", (agent["id"],))
        if turn:
            return f"its headless turn {turn['turn_id']} is still running; it can open here when that turn ends"
        sid = agent.get("session_id")
        if sid:
            t0, procs = self._procs_cache
            if time.time() - t0 > 5:
                procs = processes_with("")
                self._procs_cache = (time.time(), procs)
            hits = [(p, c) for p, c in procs if sid in c and
                    (re.search(r"(^|/|\s)(claude|codex)(\s|$)", c) or "@openai/codex" in c) and
                    not (f"--session-id {sid}" not in c and ("--fork-session" in c or re.search(r"\sfork\s", c)))]
            if hits:
                pid, cmd = hits[0]
                where = ""
                for pane in discovery.tmux_panes() if agent.get("pane") or agent["mode"] == "observed" else []:
                    if pid in pane["pids"]:
                        where = f" in tmux {pane['target']}"
                return f"session is open in another process{where} (pid {pid}: {cmd[:60]}); exit it there first"
        if agent["provider"] == "codex" and not sid and agent["mode"] != "terminal":
            return "no Codex thread id known"
        if agent["provider"] != "shell" and not agent.get("account"):
            return "no account: pick one in the agent's controls (accounts are set up on the Setup page)"
        return None

    def launch(self, agent, during_switch=False):
        aid = agent["id"]
        with self.lock:
            if self.running(aid):
                return self.terms[aid]
            if aid in self.switching and not during_switch:
                # the switch exits the CLI, then writes the new account, then launches: a launch squeezed into
                # that gap (a queued message, a browser opening the terminal) starts the old account's CLI, and
                # the hub then believes the row while the CLI runs out of the old pool
                raise PermissionError("moving to another account; it starts again by itself")
            agent = self.s.agent(aid) or agent  # never a caller's stale copy of the row
            self._procs_cache = (0.0, [])
            why = self.launch_block(agent)
            if why:
                raise PermissionError(why)
            if agent["mode"] != "terminal":
                self.s.set_agent(aid, mode="terminal", pane=None, gone=0)
                agent = self.s.agent(aid)
            if agent["provider"] in ("claude", "api") and not agent.get("session_id"):
                self.s.set_agent(aid, session_id=str(uuid.uuid4()))
                agent = self.s.agent(aid)
            if self.before_launch and aid not in self.switching and agent["provider"] != "shell":
                acct = self.before_launch(agent)
                if acct and acct != agent["account"]:
                    self.s.set_agent(aid, account=acct)
                    agent = self.s.agent(aid)
            if aid in self.held:
                self.hold(aid, False)
            donor = seed_trust(agent)
            if donor:
                self.s.event(aid, "system", f"folder trust for {launch_cwd(agent)} copied to account "
                                            f"{agent['account']} from {donor}: no trust dialog")
            p = self.paths(aid)
            old = self.terms.get(aid)
            cols, rows = old.size if old else (120, 40)
            use = None
            if agent["provider"] == "antigravity" and self.hub and getattr(self.hub, "handoff", None):
                use = self.hub.handoff.usage()
            argv = launch_argv(agent, store=self.s, use=use)
            spec = {"argv": argv, "cwd": launch_cwd(agent), "env": launch_env(agent),
                    "sock": p["sock"], "log": p["log"], "state": p["state"], "cols": cols, "rows": rows,
                    "agent": aid, "account": agent["account"], "session_id": agent.get("session_id"),
                    "nice": 5 if agent["provider"] != "shell" else 0}
            fd = os.open(p["spec"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(spec, f)
            try:
                os.unlink(p["state"])
            except OSError:
                pass
            with open(p["log"] + ".err", "ab") as err:
                holder = subprocess.Popen([sys.executable, "-m", "switchboard.ptyholder", p["spec"]], cwd=ROOT,
                                          start_new_session=True, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=err, close_fds=True)
            threading.Thread(target=holder.wait, daemon=True).start()  # reap it if it exits while we run
            end = time.time() + 10
            while time.time() < end:
                if os.path.exists(p["state"]) and os.path.exists(p["sock"]):
                    try:
                        t = self._connect(aid)
                        break
                    except OSError:
                        pass
                time.sleep(0.05)
            else:
                raise RuntimeError("the terminal did not start (see " + p["log"] + ".err)")
            self.launched_at[aid] = time.time()
            self.s.set_agent(aid, state="idle", last_activity=now())
            self.s.event(aid, "system", "launched: " + " ".join(argv[:6]) + f" (account {agent['account']})")
            return t

    def exit_cli(self, aid, interrupt=False):
        """Leave the CLI cleanly: Esc + clear composer if asked, then /exit; SIGTERM/SIGKILL as a last resort."""
        t = self.term(aid)
        if not t:
            return True
        agent = self.s.agent(aid)
        if interrupt:
            t.write("\x1b")
            end = time.time() + 15
            while time.time() < end and t.view()[1]:
                time.sleep(0.3)
            if t.view()[2]:
                t.write("\x15")  # Ctrl+U: clear the composer line
                time.sleep(0.3)
                if t.view()[2]:
                    t.write("\x03")
                    time.sleep(0.3)
        if agent["provider"] == "shell":
            t.write("\x03")  # stop whatever is running, then leave the shell
            time.sleep(0.3)
            t.write("exit\r")
        else:
            t.write("/exit" if agent["provider"] in ("claude", "api", "hermes") else "/quit")
            time.sleep(0.4)
            t.write("\r")
        for sig, wait in ((None, EXIT_WAIT_S), (signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            if sig:
                try:
                    t.signal(sig)
                except OSError:
                    pass
            end = time.time() + wait
            while time.time() < end:
                if not t.alive:
                    return True
                time.sleep(0.2)
        return not t.alive

    def busy(self, aid):
        t = self.term(aid)
        if not t or (self.s.agent(aid) or {}).get("provider") == "shell":
            return False
        ready, busy, comp = t.view()
        return busy or bool(comp) or t.background()

    def stop(self, aid, confirm=False):
        if self.busy(aid) and not confirm:
            raise NeedsConfirm("the agent is working (or has unsent text or background jobs, which stopping ends); interrupt and stop it?")
        self.hold(aid)  # stays stopped until Start (or a message for it) launches it again
        threading.Thread(target=self.exit_cli, args=(aid, True), daemon=True).start()

    def switch_account(self, aid, account, confirm=False):
        agent = self.s.agent(aid)
        if not self.running(aid):
            self.s.set_agent(aid, account=account)
            self.s.event(aid, "system", f"account set to {account}")
            return
        if self.busy(aid) and not confirm:
            raise NeedsConfirm("the agent is working (or has unsent text or background jobs, which a relaunch ends); interrupt it and switch accounts?")
        self.switching[aid] = {"to": account, "note": "exiting the CLI"}

        def run():
            try:
                hit = None
                if agent["provider"] == "claude" and agent.get("session_id"):
                    from . import transcript  # stopped on a usage-limit notice? then it is told to carry on
                    hit = transcript.limit_hit(discovery.claude_transcript(agent["session_id"]))
                if not self.exit_cli(aid, interrupt=True):
                    self.switching[aid]["note"] = "the CLI did not exit; switch abandoned"
                    time.sleep(10)
                    return
                self.s.set_agent(aid, account=account)
                self.s.event(aid, "system", f"account {agent['account']} -> {account}: relaunching the same session")
                self.switching[aid]["note"] = "relaunching"
                time.sleep(0.5)
                self.launch(self.s.agent(aid), during_switch=True)
                if self.after_switch:
                    self.after_switch(aid, agent["account"], account, hit)
            except Exception as e:
                self.s.event(aid, "error", f"account switch failed: {e}")
            finally:
                self.switching.pop(aid, None)

        threading.Thread(target=run, daemon=True).start()

    def relaunch(self, aid, upd, confirm=False):
        """Exit the CLI and start it again on the same session with upd (model/effort) applied; a stopped
        terminal just starts with them."""
        what = ", ".join(f"{k} {v or 'default'}" for k, v in upd.items()) or "same settings"
        if not self.running(aid):
            self.s.set_agent(aid, **upd)
            self.s.event(aid, "system", f"relaunch ({what})")
            self.launch(self.s.agent(aid))
            return
        if self.busy(aid) and not confirm:
            raise NeedsConfirm("the agent is working (or has unsent text); interrupt it and relaunch?")
        self.switching[aid] = {"to": upd.get("model") or "relaunch", "note": "exiting the CLI"}

        def run():
            try:
                if not self.exit_cli(aid, interrupt=True):
                    self.switching[aid]["note"] = "the CLI did not exit; relaunch abandoned"
                    time.sleep(10)
                    return
                self.s.set_agent(aid, **upd)
                self.s.event(aid, "system", f"relaunching the same session ({what})")
                self.switching[aid]["note"] = "relaunching"
                time.sleep(0.5)
                self.launch(self.s.agent(aid), during_switch=True)
            except Exception as e:
                self.s.event(aid, "error", f"relaunch failed: {e}")
            finally:
                self.switching.pop(aid, None)

        threading.Thread(target=run, daemon=True).start()

    def scrollback(self, aid):
        t = self.terms.get(aid)
        if t:
            with t.lock:
                return bytes(t.buf)
        try:
            with open(self.paths(aid)["log"], "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - KEEP))
                return f.read()
        except OSError:
            return b""

    # ---------- state for views ----------
    def status(self, agent):
        t = self.term(agent["id"])
        if not t:
            return {"running": False, "pid": None, "started_at": None, "state": "stopped"}
        ready, busy, _ = t.view()
        state = "busy" if busy else ("idle" if ready or agent["provider"] == "shell" else "starting")
        if getattr(t, "reconnecting", False):
            state = "reconnecting"
        return {"running": True, "pid": t.state.get("pid"), "started_at": iso_from_epoch(t.state["started_at"]),
                "state": state}

    # ---------- delivery: sb send -> typed input ----------
    def tick(self):
        self.s.hold_cross_project_messages()
        for t in list(self.terms.values()):
            if t.alive:
                ready, busy, _ = t.view()
                t.steady_for()
                cur = self.s.agent(t.aid)
                if cur:
                    st = "busy" if busy else "idle"
                    upd = {"state": st}
                    real = t.state.get("account")  # the holder knows which account's CLI it runs
                    if real and cur["provider"] != "shell" and real != cur["account"] and t.aid not in self.switching:
                        upd["account"] = real  # the row follows the CLI, so the handoff judges the right pool
                        self.s.event(t.aid, "system", f"the CLI runs on account {real}, not {cur['account']} as "
                                                      "recorded; record corrected")
                    if t.last_output and t.last_output > epoch(cur.get("last_activity")) + 1:
                        upd["last_activity"] = iso_from_epoch(t.last_output)
                    self.s.set_agent(t.aid, **upd)
                    if not cur.get("session_id") and cur["provider"] in ("codex", "hermes", "antigravity"):
                        now_t = time.time()
                        prev_out, prev_at = self._session_probe.get(t.aid, (-1, 0.0))
                        if t.last_output != prev_out or now_t - prev_at >= 15.0:
                            self._session_probe[t.aid] = (t.last_output, now_t)
                            if cur["provider"] == "codex":
                                self._find_codex_thread(cur, t)
                            else:
                                self._find_hermes_session(cur, t)
                    self._check_waiting(t)
                    self._heal_trust(t, cur)
                    try:
                        autoclear.check(self, cur, t)
                    except Exception as e:
                        self.s.event(t.aid, "error", f"auto-clear: {e}")
                    try:
                        stuck.check(self, cur, t)
                    except Exception as e:
                        self.s.event(t.aid, "error", f"stuck check: {e}")
                    try:
                        if self.hub:
                            claims.check_reply(self, cur, t)
                    except Exception as e:
                        self.s.event(t.aid, "error", f"claims check: {e}")
            elif self.waiting.pop(t.aid, None) and self.on_waiting:
                self.on_waiting(t.aid, False)
        self._confirm()
        if time.time() - self.pruned > 3600:
            self.pruned = time.time()
            self.prune_batches()
        rows = self.s.q("SELECT DISTINCT m.to_agent FROM messages m JOIN agents a ON a.id=m.to_agent "
                        "WHERE m.state='queued' AND a.mode='terminal'")
        for row in rows:
            agent = self.s.agent(row["to_agent"])
            if agent["paused"]:
                self._waiting_on(agent["id"], "the agent is paused; unpause it to deliver")
                continue
            from . import autopilot
            if autopilot.credit_blocked(self.s, agent):
                self._waiting_on(agent["id"], "Credit Guard active: usage credits reserved for allowed agents")
                continue
            proj = self.s.project(agent["project"]) if agent.get("project") else None
            if proj and proj.get("paused"):  # a paused project holds its agents' messages too
                self._waiting_on(agent["id"], "the project is paused; unpause it to deliver")
                continue
            from . import inbox
            hold = inbox.dispatch_paused(self.s, project=agent.get("project"), agent=agent["id"])
            if hold:
                self._waiting_on(agent["id"], f"dispatch paused awaiting human attestation {hold['id']}")
                continue
            if self.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state='delivering'", (agent["id"],)):
                continue  # one typed message at a time; the next waits for its confirmation
            if autoclear.holding(self.s, agent["id"]):
                self._waiting_on(agent["id"], "auto-clearing its context; typed once the new session starts")
                continue
            if self.hub is not None:
                from . import exhausted
                first_q = self.s.one("SELECT body FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at, id LIMIT 1",
                                     (agent["id"],))
                if first_q and not exhausted.is_recovery_slash(first_q["body"]):
                    ex = self.hub.agent_exhausted(agent)
                    if ex:
                        # F07-EXHAUSTION-WRITE-RACE: serialize redaction decision and DB write under _COLLAR_LOCK.
                        with collar._COLLAR_LOCK:
                            if collar.is_redacted(self.hub, agent["id"], None, verified=False):
                                ex = exhausted.redact(ex)
                            label = "out of context" if ex["kind"] == "out_of_context" else "out of tokens"
                            self._waiting_on(agent["id"], f"{label}: {ex['reason']}")
                        continue
            try:
                self._deliver_one(agent)
            except Exception as e:
                self.s.event(agent["id"], "error", f"delivery: {e}")

    WAITING = [(re.compile(r"trust (this folder|the files)|one you trust", re.I), "asks whether to trust its folder"),
               (re.compile(r"Do you want to (proceed|make this edit|create|run|allow|use)", re.I), "asks for permission"),
               (re.compile(r"Would you like to (run|make|apply)", re.I), "asks for approval"),
               (re.compile(r"Enter to (confirm|select)\s*·\s*Esc to (cancel|exit)", re.I), "has a choice open")]

    def _check_waiting(self, t):
        """Notice when a terminal sits on a prompt for the owner; only after it has stayed quiet for 5 s."""
        why = t.dialog()
        if why and time.time() - t.last_output < 5:
            return
        was = self.waiting.get(t.aid)
        if bool(why) != bool(was):
            self.waiting[t.aid] = why
            if not why:
                self.waiting.pop(t.aid, None)
            if self.on_waiting:
                self.on_waiting(t.aid, bool(why), why or "")

    def _heal_trust(self, t, agent):
        """A Claude CLI sitting on the folder-trust dialog for a folder the owner trusts on another of their accounts
        (where an account handoff lands it): copy the trust over and relaunch the same session, which then starts past
        the question. The CLI has not done anything yet, so nothing is lost. At most once an hour per agent: a CLI
        that asks again is left to the owner, like a folder no account trusts."""
        aid = t.aid
        if agent["provider"] != "claude" or aid in self.switching or time.time() - t.last_output < 3:
            return
        if t.dialog() != "asks whether to trust its folder" or time.time() - self.healed.get(aid, 0) < 3600:
            return
        folder = launch_cwd(agent)
        donor = seed_trust(agent)
        if not donor and not _trusts(agent_config_dir(agent), folder):
            return  # no account of the owner's trusts this folder: their question to answer
        self.healed[aid] = time.time()
        self.s.event(aid, "system", f"folder trust for {folder} copied to account {agent['account']}"
                                    f"{' from ' + donor if donor else ''}; relaunching the same session past the dialog")
        self.switching[aid] = {"to": "relaunch", "note": "leaving the trust dialog"}

        def run():
            try:
                t.write("\x1b")  # Esc on the dialog: the CLI exits
                end = time.time() + 10
                while time.time() < end and t.alive:
                    time.sleep(0.2)
                if t.alive and not self.exit_cli(aid, interrupt=True):
                    self.s.event(aid, "error", "the CLI did not leave the trust dialog; it is left to the owner")
                    return
                time.sleep(0.5)
                self.launch(self.s.agent(aid), during_switch=True)
            except Exception as e:
                self.s.event(aid, "error", f"relaunch past the trust dialog failed: {e}")
            finally:
                self.switching.pop(aid, None)

        threading.Thread(target=run, daemon=True).start()

    def page(self, aid, text, idem):
        """Page the owner about an agent (stuck.py); the hub sets on_page."""
        if self.on_page:
            self.on_page(aid, text, idem)

    def _waiting_on(self, aid, why):
        self.s.x("UPDATE messages SET error=? WHERE to_agent=? AND state='queued' AND error IS NOT ?",
                 ("waiting: " + why, aid, "waiting: " + why))

    def _maybe_page_held(self, agent, why):
        """Owner's draft or an open dialog is never typed over or Esc'd; after PUSH_CEILING_S page the owner once."""
        aid = agent["id"]
        row = self.s.one("SELECT id, created_at, (SELECT COUNT(*) FROM messages WHERE to_agent=? AND state='queued') n "
                         "FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at, id LIMIT 1", (aid, aid))
        if not row or not row["created_at"] or time.time() - epoch(row["created_at"]) < PUSH_CEILING_S:
            return
        n = row["n"]
        self.page(aid, f"{n} message{'s' if n != 1 else ''} for {aid} {'are' if n != 1 else 'is'} held behind {why}",
                  f"held-120:{aid}:{row['id']}")

    def _clear_stale_composer(self, agent, t, comp, oldest_age):
        """Enforce PUSH_CEILING_S past an abandoned 1-3 char stray typo without losing text or sending Esc/Ctrl+C.
        Saves the exact text to saved_drafts.jsonl + agent event, clears the line, and returns True if now empty."""
        aid = agent["id"]
        tried = self.__dict__.setdefault("_clear_tried", {})
        last_comp, last_ts = tried.get(aid, (None, 0.0))
        if last_comp == comp and time.time() - last_ts < 60:
            return False
        tried[aid] = (comp, time.time())
        draft = comp
        if collar.is_redacted(self.s, aid, None, verified=False):
            self.s.event(aid, "system",
                         f"cleared idle composer text (redacted) after {int(oldest_age)}s to enforce 2-min delivery ceiling")
        else:
            try:
                drafts_path = os.path.join(os.path.expanduser(os.environ.get("SB_STATE", STATE)), "saved_drafts.jsonl")
                os.makedirs(os.path.dirname(drafts_path), mode=0o700, exist_ok=True)
                with open(drafts_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "ts": now(), "agent": aid, "project": agent.get("project"),
                        "waited_s": int(oldest_age), "draft": draft,
                    }, ensure_ascii=False) + "\n")
                os.chmod(drafts_path, 0o600)
            except OSError:
                pass
            self.s.event(aid, "system",
                         f"cleared idle composer text ({draft[:120]!r}) after {int(oldest_age)}s to enforce 2-min delivery ceiling")
        for seq in ("\x05\x15", "\x01\x0b", None):
            with collar._COLLAR_LOCK:
                if collar.is_locked(self.s, aid):
                    return False
                cur = t.view()[2]
                if not cur:
                    return True
                t.write(seq if seq is not None else ("\x05" + "\x7f" * min(len(cur) + 4, 120)))
            time.sleep(0.25)
        return not t.view()[2]

    def _row_inbound_detail(self, aid, m):
        """Return `(ok, inbound_sterile)` checking current inbound collar/lock and brief rules (F08-F09a, F10b)."""
        from . import nodes
        if nodes.brief_is_stale(self.s, m):
            return False, False
        frm = m.get("from_agent")
        is_owner = frm in (None, "owner")
        sender_id = None if frm in (None, "owner", "system") else frm
        try:
            atts = json.loads(m.get("attachments") or "[]")
        except (TypeError, ValueError):
            atts = []
        try:
            inbound_sterile = bool(collar.check_inbound(
                self.s, sender_id, aid, is_owner=is_owner,
                text=m.get("body") or "", attachments=atts,
            ))
            return True, inbound_sterile
        except PermissionError:
            return False, False

    def _row_inbound_ok(self, aid, m):
        """Return True iff queued/delivering message row `m` still satisfies current inbound collar/lock and brief rules."""
        ok, _ = self._row_inbound_detail(aid, m)
        return ok

    def _save_turn_batch(self, turn_id, ids, sterile_solo):
        """Persist exact originally-typed batch membership + sterile mode durably in SQLite (F10b)."""
        entry = {"ids": list(ids), "sterile_solo": bool(sterile_solo)}
        self.__dict__.setdefault("_turn_batches", {})[turn_id] = entry
        stored = dict(self.s.setting("pty_turn_batches", {}) or {})
        stored[turn_id] = entry
        self.s.set_setting("pty_turn_batches", stored)

    def _get_turn_batch(self, turn_id):
        """Read durable batch snapshot directly from SQLite `settings["pty_turn_batches"]` (F10b).
        Never falls back to a warm in-memory cache if the durable SQLite snapshot was removed."""
        stored = self.s.setting("pty_turn_batches", {}) or {}
        if isinstance(stored, dict) and turn_id in stored:
            snap = stored[turn_id]
            self.__dict__.setdefault("_turn_batches", {})[turn_id] = snap
            return snap
        getattr(self, "_turn_batches", {}).pop(turn_id, None)
        return None

    def _prune_turn_batch_if_finished(self, turn_id):
        """Remove a durable turn batch snapshot ONLY after every row of that turn has left 'delivering' (F10b)."""
        if not turn_id:
            return
        if self.s.one("SELECT 1 n FROM messages WHERE turn_id=? AND state='delivering' LIMIT 1", (turn_id,)):
            return
        getattr(self, "_turn_batches", {}).pop(turn_id, None)
        stored = dict(self.s.setting("pty_turn_batches", {}) or {})
        if turn_id in stored:
            stored.pop(turn_id, None)
            self.s.set_setting("pty_turn_batches", stored)

    def _batch_retry_allowed(self, aid, turn_id, anchor_mid, *, fallback_sterile=False):
        """Verify ALL originally typed batch rows remain 'delivering' on `turn_id` and pass live admission (F10b).
        Fails CLOSED if no durable batch snapshot exists for a batch turn or any collared/locked panel."""
        snap = self._get_turn_batch(turn_id)
        if not snap or not snap.get("ids"):
            if str(turn_id or "").startswith("pty-batch-") or turn_id != f"pty-{anchor_mid}":
                return False
            col = collar.get_collar(self.s, aid)
            if col["mode"] != "OPEN" or col["logic_only_lock"]:
                return False
            orig_ids = [anchor_mid]
            was_sterile = False
        else:
            orig_ids = list(snap["ids"])
            if anchor_mid not in orig_ids:
                return False
            was_sterile = bool(snap.get("sterile_solo"))
        ph = ",".join("?" * len(orig_ids))
        rows = self.s.q(f"SELECT * FROM messages WHERE id IN ({ph})", orig_ids)
        if len(rows) != len(orig_ids):
            return False
        if any(r["state"] != "delivering" or r.get("turn_id") != turn_id or r.get("to_agent") != aid for r in rows):
            return False
        for cm in rows:
            ok, now_sterile = self._row_inbound_detail(aid, cm)
            if not ok:
                return False
            if now_sterile and (not was_sterile or len(rows) > 1):
                return False
        return True

    def _filter_inbound_queued(self, aid, rows):
        """Revalidate queued rows against current inbound collar/lock rules and brief provenance (inside _COLLAR_LOCK + tx).
        Holds disallowed rows, reprojects stale briefs, upgrades inbound-only triggers to sterile, and returns admissible rows."""
        from . import nodes
        ok = []
        for m in rows:
            ok_b, m, err_b = nodes.refresh_queued_brief(self.hub or self.s, m)
            if not ok_b:
                self.s.db.execute(
                    "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                    (err_b, m["id"]),
                )
                continue
            frm = m.get("from_agent")
            is_owner = frm in (None, "owner")
            sender_id = None if frm in (None, "owner", "system") else frm
            try:
                atts = json.loads(m.get("attachments") or "[]")
            except (TypeError, ValueError):
                atts = []
            try:
                inbound_sterile = bool(collar.check_inbound(
                    self.s, sender_id, aid, is_owner=is_owner,
                    text=m.get("body") or "", attachments=atts,
                ))
            except PermissionError as e:
                self.s.db.execute(
                    "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                    (str(e), m["id"]),
                )
                continue
            if inbound_sterile and not m.get("sterile"):
                m = dict(m, sterile=1)
                self.s.db.execute(
                    "UPDATE messages SET sterile=1 WHERE id=? AND state='queued'",
                    (m["id"],),
                )
            ok.append(m)
        return ok

    def _deliver_one(self, agent):
        aid = agent["id"]
        # D14: revalidate pre-lock queued backlog BEFORE launching, interrupting, or clearing the composer.
        with collar._COLLAR_LOCK:
            with self.s.tx():
                pre_rows = self.s.q("SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at LIMIT ?",
                                    (aid, BATCH_MAX))
                if not pre_rows or not self._filter_inbound_queued(aid, pre_rows):
                    return
        redacted_panel = collar.is_redacted(self.s, aid, None, verified=False)
        t = self.term(aid)
        if not t:
            if aid in self.switching:
                self._waiting_on(aid, "moving to another account")
                return
            why = self.launch_block(agent)
            if why:
                self.s.x("UPDATE messages SET error=? WHERE to_agent=? AND state='queued'", ("waiting: " + why, aid))
                return
            self.launch(agent)
            return
        ready, busy, comp = t.view()
        asking = t.dialog()
        if asking:  # never answered for the owner: a choice stays the owner's
            self._waiting_on(aid, "waiting for input" if redacted_panel else f"the CLI {asking}; answer it in the terminal")
            if not redacted_panel:
                self._maybe_page_held(agent, f"its open question ({asking})")
            return
        steady = t.steady_for()
        settled = steady > 1.5 and time.time() - self.launched_at.get(aid, 0) > 1.5
        oldest = self.s.one("SELECT MIN(created_at) t FROM messages WHERE to_agent=? AND state='queued'", (aid,))
        oldest_age = time.time() - epoch(oldest["t"]) if oldest and oldest["t"] else 0.0
        last_key = getattr(t, "last_owner_input", 0.0) or 0.0
        owner_idle = (time.time() - last_key) if last_key else steady
        # Never wipe a real human draft from the composer; only auto-clear an abandoned 1-3 char stray typo
        # (no spaces/newlines) after COMPOSER_IDLE_S of both screen stillness and keyboard silence.
        if (comp and ready and aid not in self.switching and oldest_age >= PUSH_CEILING_S
                and _is_stray_composer(comp) and steady >= COMPOSER_IDLE_S and owner_idle >= COMPOSER_IDLE_S):
            if self._clear_stale_composer(agent, t, comp, oldest_age):
                ready, busy, comp = t.view()
                settled = True  # stray typo was idle >= COMPOSER_IDLE_S before we cleared it
        has_slash = False
        pushing = False
        if busy and not comp:
            has_slash = bool(self.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state='queued' AND ltrim(body) LIKE '/%'", (aid,)))
            if not has_slash and ready and settled and aid not in self.switching and can_push_now(self.s, agent, oldest_age):
                pushing = True
            else:
                cfg = delivery_settings(self.s)
                delayed_push = (not has_slash and agent["provider"] in PUSH_PROVIDERS
                                and bool(cfg.get("push")) and aid in set(cfg.get("push_off") or ()))
                if not delayed_push:
                    self._maybe_interrupt(agent, t)
        if comp and owner_idle >= COMPOSER_IDLE_S and not redacted_panel:
            self._maybe_page_held(agent, "your draft in the composer")
        if not ready or (busy and not pushing) or comp or not settled or aid in self.switching:
            why = ("moving to another account" if aid in self.switching
                   else "no input box found on the agent's screen" if not ready
                   else "slash command waits for an idle prompt" if (busy and has_slash)
                   else "the agent is in a turn" if busy
                   else ("unsent text in its composer" if redacted_panel else f"unsent text in its composer: {comp[:40]!r}") if comp
                   else "its screen just changed; typing once it holds still for 1.5 s")
            if why:  # shown by sb status and the UI, so a queue that does not move says why
                self._waiting_on(aid, why)
            return
        if not pushing and self.before_deliver and self.before_deliver(agent):
            return  # moving to another account first; the message is typed after the relaunch
        with collar._COLLAR_LOCK:
            with self.s.tx():  # select, revalidate inbound collar, and claim atomically against lock/cancellation
                raw_ms = self.s.q("SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at LIMIT ?",
                                  (aid, BATCH_MAX))
                if not raw_ms:
                    return
                ms = self._filter_inbound_queued(aid, raw_ms)
                if not ms:
                    return
                # D12: never batch verified sterile egress messages (deliver solo and byte-exact).
                sterile_solo = bool(ms[0].get("sterile"))
                if sterile_solo:
                    ms = [ms[0]]
                else:
                    non_sterile = []
                    for item in ms:
                        if item.get("sterile"):
                            break
                        non_sterile.append(item)
                    ms = non_sterile
                if pushing and any((m["body"] or "").lstrip().startswith("/") for m in ms):
                    self._waiting_on(aid, "slash command waits for an idle prompt")
                    return
                bid = new_id("batch") if len(ms) > 1 else None
                # V6-S2-05: fresh unique turn_id per single-message attempt so retries never reuse an earlier turn_id.
                turn = f"pty-{bid}" if bid else f"pty-single-{uuid.uuid4().hex[:12]}"
                al_by_id = {}
                for m in ms:
                    al_env, al_meta = airlock.prepare_delivery(
                        self.s, m, recipient=agent, sterile=sterile_solo, persist=True,
                    )
                    al_by_id[m["id"]] = (al_env, al_meta)
                text = self._batch(agent, bid, ms, pushed=pushing, al_by_id=al_by_id) if bid else None  # the file exists before anything is claimed
                for m in ms:
                    self.s.db.execute("UPDATE messages SET state='delivering', turn_id=?, attempts=attempts+1, "
                                      "delivered_at=?, error=NULL WHERE id=? AND state='queued'", (turn, now(), m["id"]))
                # F10b: persist exact original batch membership + sterile mode durably inside the claim tx.
                self._save_turn_batch(turn, [m["id"] for m in ms], bool(sterile_solo))
            if not bid:
                m = ms[0]
                if sterile_solo:
                    # D12: preserve admitted sterile bytes verbatim (zero prose prefix, zero delivery instructions).
                    text = m["body"]
                else:
                    text = m["body"] + "".join(" " + p for p in self._attachments(m, aid=aid))
                    if m["from_agent"] and m["from_agent"] != "owner":
                        text = f"[from {m['from_agent']} via sb] {text}"
                    al_env = (al_by_id.get(m["id"]) or ("", None))[0]
                    if al_env:
                        text = airlock.wrap_text(al_env, text)
                    if pushing:
                        text = f"{text}\n{PUSH_NOTE}"
            if not sterile_solo:
                from . import handoff
                text = (autoclear.reminder(self.s, agent) + handoff.take_carry(self.s, aid)
                        + shared.take_fleet_directive(self.s, agent) + text)  # one-time prefixes after clear/switch/directive
            t.write("\x1b[200~" + text + "\x1b[201~")
            self.s.event(aid, "user", text, turn)
        # Release _COLLAR_LOCK across the 0.5 s paste-settle sleep so keystrokes/DB work never stall.
        time.sleep(0.5)
        with collar._COLLAR_LOCK:
            if not self._batch_retry_allowed(aid, turn, ms[0]["id"], fallback_sterile=sterile_solo):
                return
            t.write("\r")
        time.sleep(1.5)
        # an Enter swallowed by a paste preview leaves our text in the composer: one more Enter submits it
        # F10b + F08-F09a: recheck ALL originally typed rows + sterile consistency under _COLLAR_LOCK.
        with collar._COLLAR_LOCK:
            if not self._batch_retry_allowed(aid, turn, ms[0]["id"], fallback_sterile=sterile_solo):
                return
            comp = t.view()[2]
            if comp and (" ".join(comp.split())[:20] in " ".join(text.split()) or comp.lower().startswith("[pasted")):
                t.write("\r")
                need_alt_sleep = bool(pushing and agent["provider"] == "antigravity")
            else:
                need_alt_sleep = False
        if need_alt_sleep:
            time.sleep(0.3)
        if pushing and agent["provider"] == "antigravity":
            with collar._COLLAR_LOCK:
                if not self._batch_retry_allowed(aid, turn, ms[0]["id"], fallback_sterile=sterile_solo):
                    return
                if "(alt+m to send immediately)" in t.composer_tail().lower():
                    t.write("\x1bm")  # ONE single write of ESC+'m': split across two writes, ESC alone cancels the turn

    def _attachments(self, m, aid=None):
        from . import barrier as _barrier
        from .store import upload_path
        out = []
        recipient = aid or m.get("to_agent")
        me = self.s.agent(recipient) if (recipient and hasattr(self, "s")) else None
        if me and _barrier.unlimited(me["project"]):
            me = None
        for u in json.loads(m.get("attachments") or "[]"):
            p, _ = upload_path(u)
            if not p:
                continue
            if getattr(self, "hub", None) is not None and hasattr(self.hub, "upload_access_error"):
                err = self.hub.upload_access_error(
                    u, viewer=recipient, viewer_verified=bool(recipient), me=me,
                )
                if err:
                    continue
            out.append(p)
        return out

    def _batch(self, agent, bid, ms, pushed=False, al_by_id=None):
        """Several waiting messages as one: a short attributed list to type, every message in full in an
        owner-only Markdown file. The reply to the batch answers each message once."""
        os.makedirs(BATCHES, exist_ok=True)
        path = os.path.join(BATCHES, f"{bid}.md")
        who = lambda m: "the owner" if m["from_agent"] in (None, "owner") else m["from_agent"]
        al_by_id = al_by_id or {}
        full = [f"# {len(ms)} messages for {agent['id']} ({bid}), oldest first\n"]
        for i, m in enumerate(ms, 1):
            al_env, _ = al_by_id.get(m["id"], ("", None))
            body_full = airlock.wrap_text(al_env, m["body"]) if al_env else m["body"]
            full.append(f"## {i}. from {who(m)} · {m['id']} · {m['created_at']}\n\n{body_full}\n")
            full += [f"Attached: {p}\n" for p in self._attachments(m)]
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(full))
        lines = [f"[sb batch {bid}: {len(ms)} messages, oldest first; every one in full in {path}]"]
        if self.interrupted.pop(agent["id"], None):
            lines.append("(Your last step was interrupted so these could reach you; pick it up again afterwards.)")
        elif pushed:
            lines.append(PUSH_NOTE)
        for m in ms:
            _, al_meta = al_by_id.get(m["id"], ("", None))
            tag = airlock.batch_tag(al_meta)
            tag_prefix = f"{tag} " if tag else ""
            body = " ".join(m["body"].split())
            lines.append(f"- from {who(m)} ({m['id']}): {tag_prefix}{body[:300]}{' …' if len(body) > 300 else ''}")
        lines.append("Work through them in order; one reply covering each goes back to every sender. An independent "
                     "item can go to a temporary helper: sb helper \"task\" (10 min, at most two).")
        return "\n".join(lines)

    def _maybe_interrupt(self, agent, t):
        """The oldest waiting message has waited INTERRUPT_AFTER_S while the agent works: one Esc (never twice within
        that time, never on a choice or a draft), so the batch lands at the next prompt."""
        if agent["provider"] not in ("claude", "codex", "antigravity") or t.dialog():
            return
        oldest = self.s.one("SELECT MIN(created_at) t FROM messages WHERE to_agent=? AND state='queued'", (agent["id"],))
        logged = self.s.one("SELECT MAX(ts) t FROM events WHERE agent=? AND kind='system' AND text LIKE 'interrupted:%'",
                            (agent["id"],))  # survives a hub restart: never a second Esc within the window
        last = max(self.interrupted.get(agent["id"]) or 0, self.last_esc.get(agent["id"], 0),
                   epoch(logged["t"]) if logged and logged["t"] else 0)
        if oldest and oldest["t"] and time.time() - epoch(oldest["t"]) > INTERRUPT_AFTER_S \
                and time.time() - last > INTERRUPT_AFTER_S:
            with collar._COLLAR_LOCK:
                if collar.is_locked(self.s, agent["id"]):
                    return
                t.write("\x1b")
                self.interrupted[agent["id"]] = self.last_esc[agent["id"]] = time.time()
                self.s.event(agent["id"], "system", "interrupted: messages waited over "
                             f"{INTERRUPT_AFTER_S // 60} min; they go in as one batch at the prompt")

    def _stale_accepted(self, agent, m, t):
        """Accepted into a push provider's queue but unread for PUSH_STALE_S: Claude gets one Esc per window
        (verified C3: queued message survives Esc and submits as the next turn); other push providers page the owner."""
        aid = agent["id"]
        if t.dialog() or t.view()[2]:  # never interrupt over an open choice or an owner draft in the composer
            return
        if agent["provider"] == "claude":
            logged = self.s.one("SELECT MAX(ts) t FROM events WHERE agent=? AND kind='system' AND text LIKE 'interrupted:%'",
                                (aid,))
            last = max(self.interrupted.get(aid) or 0, self.last_esc.get(aid, 0),
                       epoch(logged["t"]) if logged and logged["t"] else 0)
            if time.time() - last > PUSH_STALE_S:
                with collar._COLLAR_LOCK:
                    if collar.is_locked(self.s, aid):
                        return
                    # V6-S2-05: verify message is STILL delivering on the same turn_id before sending Escape.
                    live = self.s.one("SELECT state, turn_id FROM messages WHERE id=?", (m["id"],))
                    if not live or live.get("state") != "delivering" or live.get("turn_id") != m.get("turn_id"):
                        return
                    t.write("\x1b")
                    self.interrupted[aid] = self.last_esc[aid] = time.time()
                    self.s.event(aid, "system", f"interrupted: pushed message waited unread over "
                                 f"{PUSH_STALE_S // 60} min; sent one Esc")
        else:
            with collar._COLLAR_LOCK:
                live = self.s.one("SELECT state, turn_id FROM messages WHERE id=?", (m["id"],))
                if not live or live.get("state") != "delivering" or live.get("turn_id") != m.get("turn_id"):
                    return
                self.page(aid, f"pushed message {m['id']} accepted by {aid} but unread for over {PUSH_STALE_S // 60} min",
                          f"push-stale:{m['id']}")

    def prune_batches(self):
        """Batch files of messages that are all finished, older than BATCH_KEEP_S."""
        try:
            names = os.listdir(BATCHES)
        except OSError:
            return
        for name in names:
            if not (name.startswith("batch-") and name.endswith(".md")):
                continue
            p = os.path.join(BATCHES, name)
            try:
                old = time.time() - os.path.getmtime(p) > BATCH_KEEP_S
            except OSError:
                continue
            if old and not self.s.one("SELECT 1 n FROM messages WHERE turn_id=? AND state IN "
                                      "('queued','delivering','delivered')", ("pty-" + name[:-3],)):
                os.remove(p)

    def _confirm(self):
        rows = self.s.q(
            "SELECT m.* FROM messages m JOIN agents a ON a.id=m.to_agent "
            "WHERE m.state IN ('delivering','delivered') AND m.turn_id LIKE 'pty-%' AND a.gone=0"
        )
        active_ids = {m["id"] for m in rows}
        for mid in list(self._confirm_checked):
            if mid not in active_ids:
                self._confirm_checked.pop(mid, None)
        for m in rows:
            try:  # one unreadable transcript must not stop every other agent's queue
                self._confirm_one(m)
            except Exception as e:
                self.s.x(
                    "UPDATE messages SET error=? WHERE id=? AND state=? AND turn_id=?",
                    (f"checking delivery: {e}"[:300], m["id"], m["state"], m["turn_id"]),
                )

    def _confirm_one(self, m):
        agent = self.s.agent(m["to_agent"])
        if not agent:
            return
        path = discovery.transcript_path(agent["provider"], agent["session_id"])
        since = epoch(m["delivered_at"])
        if not discovery.transcript_format(agent["provider"]):
            self._confirm_screen(m, agent, since)
            return
        turn_id = m["turn_id"]
        if m["state"] == "delivering":
            body = m["body"]
            if turn_id.startswith("pty-batch-"):  # a batch is found by its first line
                body = f"[sb batch {turn_id[4:]}:"
            elif not m.get("sterile") and m["from_agent"] and m["from_agent"] != "owner":
                body = f"[from {m['from_agent']} via sb] {body}"
            read_ts = discovery.transcript_read_at(path, agent["provider"], body, since) if path else None
            if read_ts:
                r_iso = read_ts if isinstance(read_ts, str) else now()
                # V6-S2-05: conditional state+turn_id transition under _COLLAR_LOCK -> tx().
                with collar._COLLAR_LOCK:
                    with self.s.tx():
                        cur = self.s.db.execute(
                            "UPDATE messages SET state='delivered', read_at=?, error=NULL "
                            "WHERE id=? AND state='delivering' AND turn_id=?",
                            (r_iso, m["id"], turn_id),
                        )
                        if cur.rowcount == 1:
                            self.retried_enter.pop(turn_id, None)
                            self._prune_turn_batch_if_finished(turn_id)
                return
            t = self.term(agent["id"])
            accepted = (m.get("error") == ACCEPTED_WAIT
                        or bool(path and discovery.transcript_accepted(path, agent["provider"], body, since))
                        or (agent["provider"] == "antigravity" and bool(t) and not t.view()[2]
                            and bool(AGY_QUEUED_RX.search(t.composer_tail()))))
            if accepted:
                if m.get("error") != ACCEPTED_WAIT:
                    with collar._COLLAR_LOCK:
                        with self.s.tx():
                            cur = self.s.db.execute(
                                "UPDATE messages SET error=? WHERE id=? AND state='delivering' AND turn_id=?",
                                (ACCEPTED_WAIT, m["id"], turn_id),
                            )
                            accepted_updated = (cur.rowcount == 1)
                    # V6-S2-05: abort immediately if the message changed state/turn_id before reaching _stale_accepted().
                    if not accepted_updated:
                        return
                else:
                    with collar._COLLAR_LOCK:
                        live_acc = self.s.one("SELECT state, turn_id FROM messages WHERE id=?", (m["id"],))
                        if not live_acc or live_acc.get("state") != "delivering" or live_acc.get("turn_id") != turn_id:
                            return
                if not t:
                    lost = agent["id"] not in self.switching
                else:
                    ready, busy, comp = t.view()
                    lost = ready and not busy and not comp and not t.dialog() and t.steady_for() >= ACCEPTED_IDLE_S
                if lost:
                    with collar._COLLAR_LOCK:
                        with self.s.tx():
                            if (m.get("attempts") or 0) < 2:
                                cur = self.s.db.execute(
                                    "UPDATE messages SET state='queued', turn_id=NULL, error=NULL "
                                    "WHERE id=? AND state='delivering' AND turn_id=?",
                                    (m["id"], turn_id),
                                )
                                if cur.rowcount == 1:
                                    self.retried_enter.pop(turn_id, None)
                                    self._prune_turn_batch_if_finished(turn_id)
                                    self.s.event(agent["id"], "system",
                                                 f"requeued {m['id']}: accepted into the CLI queue but disappeared before being read")
                            else:
                                cur = self.s.db.execute(
                                    "UPDATE messages SET state='failed', finished_at=?, error=? "
                                    "WHERE id=? AND state='delivering' AND turn_id=?",
                                    (now(), "accepted into the CLI queue twice but disappeared before being read; not retyped",
                                     m["id"], turn_id),
                                )
                                if cur.rowcount == 1:
                                    self.retried_enter.pop(turn_id, None)
                                    self._prune_turn_batch_if_finished(turn_id)
                    return
                if t and t.view()[1] and time.time() - since > PUSH_STALE_S:
                    self._stale_accepted(agent, m, t)
                return
            if time.time() - since > CONFIRM_S:
                if t and turn_id not in self.retried_enter:
                    with collar._COLLAR_LOCK:
                        # F10b + F08-F09a: recheck EVERY originally typed batch row (including requeued/failed rows)
                        # and verify sterile solo classification has not tightened since typing.
                        if self._batch_retry_allowed(
                            agent["id"], turn_id, m["id"], fallback_sterile=bool(m.get("sterile")),
                        ):
                            comp = t.view()[2]
                            if comp and (" ".join(comp.split())[:20] in " ".join(body.split()) or comp.lower().startswith("[pasted")):
                                self.retried_enter[turn_id] = time.time()
                                t.write("\r")
                                return
                if turn_id in self.retried_enter and time.time() - self.retried_enter[turn_id] < 15:
                    return
                with collar._COLLAR_LOCK:
                    with self.s.tx():
                        cur = self.s.db.execute(
                            "UPDATE messages SET state='failed', finished_at=?, error=? "
                            "WHERE id=? AND state='delivering' AND turn_id=?",
                            (now(), "typed once but not seen in the session transcript; not retyped", m["id"], turn_id),
                        )
                        if cur.rowcount == 1:
                            self._prune_turn_batch_if_finished(turn_id)
                            if not self.s.one("SELECT 1 n FROM messages WHERE turn_id=? AND state='delivering' LIMIT 1", (turn_id,)):
                                self.retried_enter.pop(turn_id, None)
            return
        t = self.term(agent["id"])
        if t:  # done only at a real idle prompt: not mid-turn, not on an approval or other choice
            ready, busy, comp = t.view()
            if busy or not ready or comp or t.dialog():
                return
        if path:
            try:
                st = os.stat(path)
                fsig = (path, st.st_size, st.st_mtime_ns, int(t.last_output or 0) if t else 0)
            except OSError:
                fsig = None
            if fsig is not None and self._confirm_checked.get(m["id"]) == fsig:
                return
            from . import exhausted, transcript
            text, ts = transcript.last_reply(path, agent["provider"])
            if ts and epoch(ts) >= since - 1:
                if not t or t.steady_for() > 2:  # not "no output": footers repaint
                    fire_reply = False
                    with collar._COLLAR_LOCK:
                        with self.s.tx():
                            answered = turn_id.startswith("pty-batch-") and self.s.one(  # one reply per sender per batch
                                "SELECT 1 n FROM messages WHERE turn_id=? AND from_agent IS ? AND state='done' AND id<>?",
                                (turn_id, m["from_agent"], m["id"]))
                            cur = self.s.db.execute(
                                "UPDATE messages SET state='done', finished_at=?, reply=? "
                                "WHERE id=? AND state='delivered' AND turn_id=?",
                                (now(), (text or "")[:20000], m["id"], turn_id),
                            )
                            if cur.rowcount == 1:
                                self._confirm_checked.pop(m["id"], None)
                                fire_reply = bool(self.on_reply and not answered)
                    if fire_reply:
                        self.on_reply(agent, m, text or "")
                return
            err = exhausted.turn_error(agent, path=path, screen=(t.text() if t else None),
                                       since=since, last_output=(t.last_output if t else None))
            if err:
                if not t or t.steady_for() > 2:
                    label = "out of context" if err["kind"] == "out_of_context" else "out of tokens"
                    with collar._COLLAR_LOCK:
                        with self.s.tx():
                            reason = collar.REDACTED_MARKER if collar.is_redacted(self.s, agent["id"], None, verified=False) else err["reason"]
                            cur = self.s.db.execute(
                                "UPDATE messages SET state='failed', finished_at=?, error=? "
                                "WHERE id=? AND state='delivered' AND turn_id=?",
                                (now(), f"{label}: {reason}"[:300], m["id"], turn_id),
                            )
                            if cur.rowcount == 1:
                                self._confirm_checked.pop(m["id"], None)
                return
            if fsig is not None:
                self._confirm_checked[m["id"]] = fsig
        elif t:
            from . import exhausted
            err = exhausted.turn_error(agent, screen=t.text(), since=since, last_output=t.last_output)
            if err and t.steady_for() > 2:
                label = "out of context" if err["kind"] == "out_of_context" else "out of tokens"
                with collar._COLLAR_LOCK:
                    with self.s.tx():
                        reason = collar.REDACTED_MARKER if collar.is_redacted(self.s, agent["id"], None, verified=False) else err["reason"]
                        cur = self.s.db.execute(
                            "UPDATE messages SET state='failed', finished_at=?, error=? "
                            "WHERE id=? AND state='delivered' AND turn_id=?",
                            (now(), f"{label}: {reason}"[:300], m["id"], turn_id),
                        )
                        if cur.rowcount == 1:
                            self._confirm_checked.pop(m["id"], None)
        else:
            with collar._COLLAR_LOCK:
                with self.s.tx():
                    self.s.db.execute(
                        "UPDATE messages SET state='done', finished_at=? WHERE id=? AND state='delivered' AND turn_id=?",
                        (now(), m["id"], turn_id),
                    )

    def _confirm_screen(self, m, agent, since):
        """CLIs whose sessions we cannot read (Gemini): delivered once the composer is empty again, done when the
        terminal has been idle and quiet for a few seconds; the reply is not recorded."""
        turn_id = m["turn_id"]
        t = self.term(agent["id"])
        if not t:
            with collar._COLLAR_LOCK:
                with self.s.tx():
                    self.s.db.execute(
                        "UPDATE messages SET state='done', finished_at=? WHERE id=? AND state=? AND turn_id=?",
                        (now(), m["id"], m["state"], turn_id),
                    )
                    self._prune_turn_batch_if_finished(turn_id)
            return
        ready, busy, comp = t.view()
        quiet = t.steady_for() > 4
        if m["state"] == "delivering" and ready and not comp and time.time() - since > 2:
            with collar._COLLAR_LOCK:
                with self.s.tx():
                    cur = self.s.db.execute(
                        "UPDATE messages SET state='delivered' WHERE id=? AND state='delivering' AND turn_id=?",
                        (m["id"], turn_id),
                    )
                    if cur.rowcount == 1:
                        self._prune_turn_batch_if_finished(turn_id)
        elif m["state"] == "delivered" and ready and not busy and not comp and not t.dialog() and quiet \
                and time.time() - since > 6:  # done only at a real idle prompt: no draft, no approval or other choice
            with collar._COLLAR_LOCK:
                with self.s.tx():
                    self.s.db.execute(
                        "UPDATE messages SET state='done', finished_at=? WHERE id=? AND state='delivered' AND turn_id=?",
                        (now(), m["id"], turn_id),
                    )

    def _find_codex_thread(self, agent, t):
        sid = autoclear.codex_claim(self.s, agent["id"], discovery.recent_codex_rollouts(1),
                                    (agent.get("cwd"), launch_cwd(agent)), t.state.get("started_at") or 0)
        if sid:
            self.s.set_agent(agent["id"], session_id=sid)

    def _find_hermes_session(self, agent, t):
        """Hermes and Antigravity: the newest unclaimed session started in the agent's folder since launch."""
        if agent["provider"] == "antigravity":
            from . import antigravity as hermes
        else:
            from . import hermes
        taken = {r["session_id"] for r in self.s.q("SELECT session_id FROM agents WHERE session_id IS NOT NULL")}
        st = autoclear.state(self.s, agent["id"]) or {}
        since = t.state.get("started_at") or 0
        if agent["provider"] == "antigravity" and st.get("antigravity"):
            if st.get("from_session"):
                taken.add(st["from_session"])  # after auto-clear: never re-claim the cleared conversation
            since = max(since, st.get("ts") or 0)
        home = next((a["config_dir"] for a in discovery.accounts() if a["name"] == agent["account"]), None)
        if agent["provider"] == "antigravity":
            sid = hermes.new_session(agent["cwd"], since, taken, home, agent_id=agent["id"], screen_text=t.text())
        else:
            sid = hermes.new_session(agent["cwd"], since, taken, home)
        if sid:
            if agent["provider"] == "antigravity" and st.get("antigravity") and st.get("phase") == "moved":
                self.s.set_setting(autoclear._key(agent["id"]), None)
            self.s.set_agent(agent["id"], session_id=sid)


class NeedsConfirm(Exception):
    pass
