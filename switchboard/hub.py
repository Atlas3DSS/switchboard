"""Switchboard hub: HTTP API + dashboard + delivery loop. Run: python3 -m switchboard.hub"""
import gzip
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import accounts, airlock, autoclear, autopilot, barrier, blind_review, boardwatch, branches, chains, claims, collapse, collar, config, coprocessor_axiom, credits, discovery, exhausted, fieldnotes, fleet, ghost, gym, handoff, helpers, hosts, inbox, ingine, insights, jobs, kill, launch_profiles, league, league_views, leasedecay, ledger, local_checks, memory, nlp_router, nodes, obs_indist, omni, oodpfa, oofda, orphans, provider_ban, queues, quota, rewind, schedules, seal, shape_radio, sop_metrics, spawner, subagent_guard, team, terminals, tokenrate, trace, vast, phone, retention, sessions, shared, sources, transcript, ws
from .runner import Runner
from .terminals import PROVIDERS, NeedsConfirm, Terminals, is_fable
from .store import STATE, Store, epoch, iso_from_epoch, new_id, now, save_upload, upload_meta, upload_meta_checked, upload_path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
SEED = os.path.join(config.CONFIG_DIR, "projects.json")  # optional: projects to create on start (see examples/)
PANES = os.path.join(config.CONFIG_DIR, "panes.json")  # optional: tmux pane -> Codex thread id, when not inferable
PORT = int(os.environ.get("SB_PORT", "8802"))
# The hub has no login: it answers only requests addressed to this machine's loopback name (no DNS rebinding) and
# never a page from another site (Origin). SB_ALLOWED_HOSTS adds names, e.g. "box.tailnet.ts.net:8802" behind a proxy.
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"} | {
    h.strip().lower() for h in os.environ.get("SB_ALLOWED_HOSTS", "").split(",") if h.strip()}
SIMPLE_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain")
# Router (Switchboard chat) model per provider; the built-in agent uses its account's own model.
ROUTER_MODELS = {"claude": "claude-sonnet-5-5"}
STALE_S = 3 * 86400
SEND_TIMEOUT_S = 20  # one send to a browser terminal taking longer ends that connection (the page reconnects)
WS_CHUNK = 256 * 1024  # coalesce live terminal output up to this size per WebSocket frame
WS_MAX_BACKLOG = 4 * 1024 * 1024  # collapse or abort a browser falling this far behind


def code_fingerprint():
    """Hash of switchboard/*.py on disk; the UI compares it with the one this process started with."""
    import hashlib
    h = hashlib.sha1()
    pkg = os.path.join(ROOT, "switchboard")
    for name in sorted(os.listdir(pkg)):
        if name.endswith(".py"):
            h.update(name.encode())
            with open(os.path.join(pkg, name), "rb") as f:
                h.update(f.read())
    return h.hexdigest()[:12]


_SKIP_WALK_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", "Box", ".mypy_cache", ".pytest_cache"})
_LINE_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)$")
_URI_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://")
_NON_PATH_SCHEME_RE = re.compile(r"^(javascript|data|mailto|tel|vbscript|about|blob):", re.I)


def _desktop_env():
    """Environment for launching GUI desktop openers (gio / xdg-open) from a systemd user service."""
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("DISPLAY", ":0.0")
    env.setdefault("XAUTHORITY", os.path.expanduser("~/.Xauthority"))
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def _strip_location_suffix(path_str):
    """Strip trailing #L12-L34 or :12:34 line/col markers when the raw path itself does not exist."""
    if os.path.exists(path_str):
        return path_str
    stripped = _LINE_SUFFIX_RE.sub("", path_str)
    return stripped or path_str


def _shallow_find(root, rel, max_depth=4, max_dirs=400):
    """Bounded symlink-safe search inside root for a relative path or filename suffix (never enters Box or symlinks)."""
    if not root or not os.path.isdir(root):
        return None
    real_root = os.path.realpath(root)
    home = os.path.realpath(os.path.expanduser("~"))
    if real_root in ("/", home, "/mnt"):
        return None
    want = rel.strip("/")
    if not want:
        return None
    want_suffix = "/" + want
    queue = [(real_root, "", 0)]
    visited = 0
    best = None
    while queue and visited < max_dirs:
        cur, cur_rel, depth = queue.pop(0)
        visited += 1
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for ent in entries:
            name = ent.name
            if name in _SKIP_WALK_DIRS:
                continue
            cand_rel = f"{cur_rel}/{name}" if cur_rel else name
            if cand_rel == want or cand_rel.endswith(want_suffix):
                if best is None or len(cand_rel) < len(best[0]):
                    best = (cand_rel, ent.path)
            if depth < max_depth:
                try:
                    if ent.is_dir(follow_symlinks=False):
                        queue.append((ent.path, cand_rel, depth + 1))
                except OSError:
                    pass
    return best[1] if best else None


def resolve_local_path(raw, agent_cwd=None, project_cwd=None, workspace=None):
    """Resolve a file:// URI, absolute path, ~/path, or partial/relative path against agent/project cwd."""
    workspace = workspace or config.workspace()
    s = (raw or "").strip().strip("`\"'<>")
    if not s or any(c in s for c in "\x00\n\r"):
        return None
    if s.lower().startswith("file://"):
        u = urlparse(s)
        host = u.netloc or ""
        path = unquote(u.path or "")
        if host and host.lower() != "localhost":
            s = unquote(host) + path
        else:
            s = path
        if not s:
            return None
    s = _strip_location_suffix(s)
    s = os.path.expanduser(s)
    if os.path.isabs(s):
        if os.path.exists(s):
            return os.path.normpath(s)
        # Try stripping a stray leading '/' (e.g. '/switchboard/hub.py' meaning repo-relative)
        rel = s.lstrip("/")
    else:
        rel = s
    rel_clean = _strip_location_suffix(rel).lstrip("./") if rel.startswith("./") else _strip_location_suffix(rel)
    proj_roots = ([project_cwd] if isinstance(project_cwd, str) else list(project_cwd or []))
    search_roots = [r for r in (agent_cwd, *proj_roots) if isinstance(r, str) and r]
    bases = []
    for b in search_roots:
        cur = os.path.expanduser(b)
        for _ in range(5):
            if cur and cur not in bases:
                bases.append(cur)
            parent = os.path.dirname(cur)
            if not parent or parent == cur or cur == os.path.expanduser("~"):
                break
            cur = parent
    for b in (workspace, os.path.join(workspace, "experiments"), os.path.expanduser("~")):
        if b and b not in bases:
            bases.append(b)
    for base in bases:
        cand = os.path.normpath(os.path.join(base, rel_clean))
        if os.path.exists(cand):
            return cand
    # Bounded shallow search inside agent_cwd (then project_cwd dirs) for partial paths or bare filenames
    for root in search_roots:
        hit = _shallow_find(os.path.expanduser(root), rel_clean)
        if hit and os.path.exists(hit):
            return os.path.normpath(hit)
    return None


def _desktop_open_cmd():
    """Prefer 'gio open' (inherits MIME supertypes like text/x-python -> text/plain without XDG_CURRENT_DESKTOP)."""
    gio = shutil.which("gio")
    return ([gio, "open"], "gio") if gio else (["xdg-open"], "xdg-open")


def open_desktop(target, agent_cwd=None, project_cwd=None, workspace=None, spawn=subprocess.Popen, reveal=False):
    """Open an http(s) URL in the owner's browser, a local folder in the file manager, or a local file via gio/xdg-open.
    When reveal=True (Ctrl+Click), opens the item's containing folder instead of the file itself."""
    workspace = workspace or config.workspace()
    raw = (target or "").strip()
    if not raw or any(c in raw for c in "\x00\n\r"):
        raise ValueError("empty or invalid target")
    env = _desktop_env()
    m = _URI_SCHEME_RE.match(raw)
    if m:
        scheme = m.group(1).lower()
        if scheme in ("http", "https"):
            cmd, opener = _desktop_open_cmd()
            spawn([*cmd, raw], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  start_new_session=True, env=env)
            return {"ok": True, "kind": "url", "target": raw, "opener": opener}
        if scheme != "file":
            raise ValueError(f"unsupported link scheme: {scheme}")
    else:
        m2 = _NON_PATH_SCHEME_RE.match(raw)
        if m2:
            raise ValueError(f"unsupported link scheme: {m2.group(1).lower()}")
    resolved = resolve_local_path(raw, agent_cwd=agent_cwd, project_cwd=project_cwd, workspace=workspace)
    if not resolved:
        raise LookupError(raw)
    if reveal or os.path.isdir(resolved):
        folder = resolved if os.path.isdir(resolved) else (os.path.dirname(resolved) or "/")
        opener = shutil.which("thunar") or "xdg-open"
        spawn([opener, folder], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              start_new_session=True, env=env)
        res = {"ok": True, "kind": "dir", "path": folder, "opener": os.path.basename(opener)}
        if reveal and folder != resolved:
            res["item"] = resolved
        return res
    cmd, opener = _desktop_open_cmd()
    spawn([*cmd, resolved], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
          start_new_session=True, env=env)
    return {"ok": True, "kind": "file", "path": resolved, "opener": opener}


CODE_AT_START = code_fingerprint()
STARTED_AT = time.time()


def _talkable(a):
    return not a.get("gone") and a["provider"] in discovery.AGENT_CLIS and a.get("role") not in ("desk", "helper") \
        and a.get("project") not in (None, "unsorted")


def notice_source(source, text=""):
    """What filed a notice no agent did: the systemd unit it ran in (suffix dropped), else the 'name: ' its text
    opens with. None when neither tells."""
    source = re.sub(r"\.(service|timer|scope)$", "", (source or "").strip())
    if source:
        return source[:80]
    m = re.match(r"([A-Za-z0-9][\w.@-]{2,59}): ", text or "")
    return m.group(1) if m else None


GATHER_NUDGE = ("[Switchboard: the owner moved every agent of your type to account {account}, so your session was relaunched "
                "there. Nothing in the conversation was lost, but the relaunch ended anything you had running in the "
                "background (waits, monitors, background shells). Restart whatever it stopped and carry on with your "
                "work; if you had nothing in progress, no reply is needed.]")


class Hub:
    def __init__(self, store=None):
        self.s = store or Store()
        self.s._lead_of = self.lead_of
        shared.read_grants = self.s.read_grants
        shared.outside = self.s.outside
        shared.lead_of = self.lead_of
        self.r = Runner(self.s)
        self.r.hub = self
        self.t = Terminals(self.s)
        self.t.hub = self
        self.omni = omni.OmniBus(self)
        self.sweeps = spawner.SWEEPS
        from . import antigravity
        antigravity.NO_XHIGH.update(self.s.setting("agy_no_xhigh", []) or [])  # models the API refused XHigh for
        if not os.environ.get("SB_STATE"):  # only wire live global hooks for the real hub, never unit tests
            antigravity.ensure_box_guard()
        self.source_cache = {}
        self._model_checked = {}  # agent id -> (transcript, size) last read for its model
        self._reply_checked = {}  # agent id -> (path, size, mtime_ns) last read for last_reply
        self._usage_checked = {}  # agent id -> (path, size, mtime_ns, checked_at) last read for usage_stats
        self._decision_cond = threading.Condition()
        self._decision_gen = 0
        self.owner_token = barrier.ensure_owner_token(self.s.state_dir)
        self._agent_pids = {}  # live hub-recorded {pid: (agent_id, start_time_ticks)} for verified peer-PID authentication
        self.stop_flag = threading.Event()
        self.http = None
        self._http_bound = False
        self.seed()
        self.ensure_project_dirs()
        self.focus = self.s.setting("owner_focus")
        self.t.on_waiting = self.waiting_changed
        self.t.on_page = lambda aid, text, idem: self.notify(aid, text, kind="stuck", idem=idem)
        self.handoff = handoff.Handoff(self)
        self.insights = insights.Insights(self)
        self.traces = trace.Traces()
        self.t.before_launch = self.handoff.before_launch
        self.t.before_deliver = self.handoff.before_deliver
        self.t.after_switch = self.handoff.after_switch
        self.t.on_reply = self.terminal_replied
        self._ix = None  # past-session search index (sessions.db), opened on first use
        self.migrate_terminals()
        memory.recover(self.s)
        chains.init(self.s)
        autopilot.init(self.s)
        queues.init(self.s)
        oofda.init(self.s)
        oodpfa.init(self.s)
        self.vast = vast.VastManager(self)
        try:
            queues.tick(self)
        except Exception:
            pass
        self.t.reattach_all()
        self.ensure_router()
        self.r.summary_fn = self.router_summary
        self.r.account_fn = lambda a: handoff.turn_account(self, a)

    # ---------- seed / config ----------
    def migrate_terminals(self):
        """v2: every Claude/Codex agent becomes a terminal agent (launched lazily). Agents with a headless turn still
        running are converted by convert_managed once that turn ends. The front desk is retired."""
        if self.s.setting("terminals_v2"):
            return
        for a in self.s.agents():
            if a.get("role") == "desk":
                self.s.set_agent(a["id"], gone=1, state="stopped")
            elif a["provider"] in ("claude", "codex") and a["mode"] == "observed":
                self.s.set_agent(a["id"], mode="terminal", project_pinned=1)
        self.s.set_setting("terminals_v2", True)
        self.convert_managed()

    def router_account(self):
        """The account the Switchboard chat runs on: your choice in settings, else the first non-banned one that can run
        headless turns (Codex, an API account, or Claude Code when unbanned)."""
        accts = [a for a in discovery.accounts()
                 if a["kind"] in ("claude", "codex", "api") and not provider_ban.is_banned(a["kind"], self)]
        want = self.s.setting("router_account")
        return next((a for a in accts if a["name"] == want), None) or (accts[0] if accts else None)

    def ensure_router(self):
        """Retire the former router; projects communicate only within their own island."""
        a = self.s.agent("desk")
        if a:
            self.r.interrupt("desk", note="desk removed by owner; projects isolated")
            if self.t.running("desk"):
                self.t.exit_cli("desk", interrupt=True)
            self.s.set_agent("desk", gone=1, paused=1, state="stopped")
            self.s.x("UPDATE projects SET lead=NULL WHERE lead='desk'")
        self.s.hold_cross_project_messages()

    def router_summary(self):
        """Very small: one line per project that has agents, one line for the rest."""
        agents = [a for a in self.s.agents() if a.get("role") != "desk" and a["provider"] != "shell"]
        lines, idle = ["PROJECTS (id - name: agents · next step)"], []
        for p in self.s.projects():
            if p["archived"]:
                continue
            mine = [a for a in agents if a["project"] == p["id"]]
            if not mine:
                idle.append(p["id"])
                continue
            ags = ", ".join(f"{a['id']} ({self.t.status(a)['state']}, {a['model'] or 'default'})" for a in mine)
            nxt = " ".join((p.get("next_step") or p.get("goal") or "").split())[:70]
            lines.append(f"- {p['id']} - {p['name']}: {ags} · {nxt}")
        if idle:
            lines.append("No agents yet: " + ", ".join(idle))
        return "\n".join(lines)

    def convert_managed(self):
        running = {r["to_agent"] for r in self.r.running_turns()}
        for a in self.s.agents():
            if a["mode"] == "managed" and a.get("role") != "desk" and a["id"] not in running:
                self.s.set_agent(a["id"], mode="terminal", state="idle")
                self.s.event(a["id"], "system", "now a terminal agent (opens on first use)")

    def seed(self):
        try:
            with open(SEED) as _seed_f:
                seed = json.load(_seed_f)
        except (OSError, ValueError):
            seed = []
        dead = set(kill.killed(self))
        for p in seed:
            if p["id"] in dead:  # the owner killed it: the seed file does not bring it back
                continue
            if not self.s.project(p["id"]):
                self.s.upsert_project(p)
            else:  # keep owner edits to text fields; refresh sources/match from the seed file
                self.s.upsert_project({"id": p["id"], "sources": p.get("sources", []), "match": p.get("match", {})})

    def project_dir(self, p):
        """The project's working folder: the first of its match.cwd dirs that exists."""
        return next((d for d in (os.path.expanduser(x) for x in ((p or {}).get("match") or {}).get("cwd") or [])
                     if os.path.isdir(d)), None)

    def ensure_project_dir(self, pid):
        """Give a project with no existing folder its own WORKSPACE/<id>, and return the project's folder."""
        p = self.s.project(pid)
        if not p:
            return None
        d = self.project_dir(p)
        if d:
            return d
        d = os.path.join(config.workspace(), discovery.slug(pid))
        os.makedirs(d, exist_ok=True)
        match = dict(p.get("match") or {})
        match["cwd"] = [d] + list(match.get("cwd") or [])
        self.s.upsert_project({"id": pid, "match": match})
        return d

    def ensure_project_dirs(self):
        for p in self.s.projects():
            if not p["archived"]:
                self.ensure_project_dir(p["id"])

    def pane_overrides(self):
        try:
            return json.load(open(PANES))
        except (OSError, ValueError):
            return {}

    # ---------- observed sessions ----------
    def project_for(self, cwd, pane_session=None, text=""):
        best, best_len = None, -1
        for p in self.s.projects():
            m = p.get("match") or {}
            if pane_session and pane_session in (m.get("panes") or []):
                return p["id"]
            for pre in m.get("cwd") or []:
                pre = os.path.expanduser(pre).rstrip("/")
                if cwd and (cwd == pre or cwd.startswith(pre + "/")) and len(pre) > best_len:
                    best, best_len = p["id"], len(pre)
        return best or "unsorted"

    def sync_observed(self):
        managed = {a["session_id"] for a in self.s.agents(include_gone=True) if a["mode"] != "observed"}
        live = discovery.claude_live_sessions()
        panes = discovery.tmux_panes()
        overrides = self.pane_overrides()
        seen = set()
        claimed_rollouts = set(overrides.values())
        rollouts = None

        self.follow_cleared(live)

        def upsert(aid, **kw):
            seen.add(aid)
            cur = self.s.agent(aid)
            if not cur:
                self.s.add_agent({"id": aid, "mode": "observed", "state": kw.get("state", "idle"), **kw})
                return
            if cur["mode"] != "observed":
                return
            upd = {k: v for k, v in kw.items() if not (k == "project" and cur["project_pinned"])}
            prev = cur["state"]
            upd["gone"] = 0
            self.s.set_agent(aid, **upd)
            if prev == "busy" and kw.get("state") == "idle":
                self.r.close_observed_turns(self.s.agent(aid))

        # Claude sessions (interactive in panes, interactive elsewhere, background)
        for sess in live:
            sid = sess.get("sessionId")
            if not sid or sid in managed:
                continue
            pane = next((p for p in panes if sess.get("pid") and sess["pid"] in p["pids"]), None)
            if not pane:
                pane = next((p for p in panes if p["claude_session"] == sid and p["kind"] == "claude"), None)
            aid = discovery.slug(pane["session"]) if pane else "c-" + discovery.slug(sess.get("name") or sid[:8])
            path = discovery.claude_transcript(sid)
            mtime = os.path.getmtime(path) if path else None
            status = sess.get("status") or sess.get("state") or "idle"
            state = "busy" if status in ("busy", "running") else ("held" if status == "blocked" else "idle")
            upsert(aid, project=self.project_for(sess.get("cwd"), pane and pane["session"]),
                   title=pane["session"] if pane else (sess.get("name") or aid), provider="claude",
                   account=(pane or {}).get("account") or sess.get("_account_dir"), session_id=sid,
                   cwd=sess.get("cwd"), pane=pane["target"] if pane else None, state=state,
                   last_activity=iso_from_epoch(mtime) if mtime else None,
                   last_text=(discovery.last_assistant_text(path, "claude")[-400:] if path else ""))
        # Codex panes
        for pane in panes:
            if pane["kind"] != "codex":
                continue
            aid = discovery.slug(pane["session"])
            thread = overrides.get(pane["target"]) or overrides.get(pane["session"])
            path = discovery.codex_rollout(thread) if thread else None
            if not path:
                if rollouts is None:
                    rollouts = discovery.recent_codex_rollouts(7)
                for m, p, meta in rollouts:
                    tid = meta.get("id")
                    if tid and tid not in claimed_rollouts and meta.get("cwd") == pane["cwd"] and \
                            meta.get("originator") == "codex-tui":
                        thread, path = tid, p
                        claimed_rollouts.add(tid)
                        break
            mtime = os.path.getmtime(path) if path else None
            state = "busy" if mtime and time.time() - mtime < 20 else "idle"
            upsert(aid, project=self.project_for(pane["cwd"], pane["session"]), title=pane["session"],
                   provider="codex", account=self.default_accounts().get("codex"), session_id=thread, cwd=pane["cwd"], pane=pane["target"],
                   state=state, last_activity=iso_from_epoch(mtime) if mtime else None,
                   last_text=(discovery.last_assistant_text(path, "codex")[-400:] if path else ""))
        for a in self.s.agents():
            if a["mode"] == "observed" and a["id"] not in seen:
                self.s.set_agent(a["id"], gone=1, state="stopped")

    def follow_cleared(self, live):
        """/clear (or /resume) inside a Claude or Antigravity terminal starts another session in the same process:
        follow it, so the agent's chat, usage and next launch use the new session instead of the old one."""
        from . import antigravity
        by_pid = {s["pid"]: s.get("sessionId") for s in live if s.get("pid") and s.get("sessionId")}
        taken = {r["session_id"] for r in self.s.q("SELECT session_id FROM agents WHERE session_id IS NOT NULL")}
        accts = None
        for a in self.s.agents():
            if a["mode"] != "terminal" or a["provider"] not in ("claude", "antigravity"):
                continue
            if a["provider"] == "claude":
                pid = self.t.status(a)["pid"]
                sid = by_pid.get(pid)
            else:
                t = self.t.term(a["id"])
                if not t or not t.alive or not a.get("cwd"):
                    continue
                if accts is None:
                    accts = {x["name"]: x.get("config_dir") for x in discovery.accounts() if x["kind"] == "antigravity"}
                sid = antigravity.follow_session(a["cwd"], a.get("session_id"), t.text(),
                                                 since=t.state.get("started_at") or 0, taken=taken,
                                                 d=accts.get(a.get("account")), agent_id=a["id"])
            if not sid or sid == a["session_id"]:
                continue
            other = self.s.one("SELECT id FROM agents WHERE session_id=? AND id<>?", (sid, a["id"]))
            if other and self.s.agent(other["id"])["mode"] != "observed":
                continue
            if other:  # picked up as an observed session a moment ago
                self.s.set_agent(other["id"], gone=1, state="stopped", session_id=None)
            row = memory.session_ended(self, a, a["session_id"], "cleared or switched in the terminal")
            autoclear.followed(self.s, a, a["session_id"], row)
            self.s.set_agent(a["id"], session_id=sid, context_tokens=0)
            taken.add(sid)
            self.s.event(a["id"], "system", f"now on session {sid} (cleared or switched in the terminal)")

    # ---------- past sessions ----------
    @property
    def ix(self):
        if self._ix is None:
            self._ix = sessions.Index()
        return self._ix

    def index_sessions(self):
        self.ix.refresh()

    def session_view(self, x):
        """A search hit plus what resuming it would do: open its agent, or add one to a project (maybe a new one)."""
        a = self.s.one("SELECT id, project FROM agents WHERE session_id=? AND gone=0", (x["id"],))
        pid = (a or {}).get("project") or self.project_for(x["cwd"])
        p = self.s.project(pid) if pid != "unsorted" else None
        return {**{k: v for k, v in x.items() if k != "path"}, "agent": (a or {}).get("id"),
                "project": p["id"] if p else None, "project_name": p["name"] if p else None}

    def search_sessions(self, q="", limit=30, headless=False):
        if not self.ix.count():
            self.ix.refresh()
        return {"sessions": [self.session_view(x) for x in self.ix.search(q, limit, headless)],
                "indexed": self.ix.count(), "indexing": self.ix.busy}

    def subagents(self, hours=72, model=None, agent=None, limit=20):
        """Subagents (Claude's Agent/Task tool) started recently, newest first, each with the agent or past
        session that spawned it."""
        parents = {}
        if agent:
            a = self.s.agent(agent)
            if not a:
                raise LookupError(agent)
            if not a["session_id"]:
                return {"subagents": []}
        out = []
        for x in discovery.subagents(hours, model):
            sid = x["parent_session"]
            if agent and sid != a["session_id"]:
                continue
            if sid not in parents:
                row = self.s.one("SELECT id, project FROM agents WHERE session_id=? ORDER BY gone LIMIT 1", (sid,))
                sess = None if row or self.ix.busy else self.ix.find(sid)  # never wait on a full re-index
                parents[sid] = {"agent": row["id"] if row else None, "project": row["project"] if row else None,
                                "session_title": (sess or {}).get("title") or (sess or {}).get("first_ask") or ""}
            out.append({**x, **parents[sid]})
            if len(out) >= limit:
                break
        return {"subagents": out}

    def relaunch(self, aid, b):
        """Restart an agent's CLI on the same session, optionally with another model or effort
        (like `codex --model X`). A headless agent takes them on its next turn."""
        a = self.s.agent(aid)
        if not a:
            raise LookupError(aid)
        collar.check_lock_action(self, aid, "relaunch")
        if a.get("role") == "desk" or a["provider"] not in PROVIDERS or a["provider"] == "shell":
            raise ValueError("only agent CLIs can be relaunched (not the Switchboard chat or a shell)")
        target_prov = b.get("provider") or a["provider"]
        provider_ban.check_provider(target_prov, self, model=b.get("model"), action=f"relaunch {aid}")
        upd = {k: (b[k] or None) for k in ("model", "effort") if k in b}
        carry = None
        if b.get("provider") and b["provider"] != a["provider"]:  # another CLI: its conversation starts over
            if a["mode"] != "terminal":
                raise ValueError("only a terminal agent can move to another provider")
            prov = b["provider"]
            if prov not in discovery.AGENT_CLIS:
                raise ValueError(f"provider must be one of {', '.join(discovery.AGENT_CLIS)}")
            acct = b.get("account") or self.default_accounts().get(prov)
            if acct not in {x["name"] for x in discovery.accounts() if x["kind"] == prov}:
                raise ValueError(f"account {acct} is not a {prov} account")
            carry = self._carry_over(a, prov)
            upd.update(provider=prov, account=acct, session_id=None, model=b.get("model") or None,
                       effort=b.get("effort") or None)
        if a["mode"] == "managed":
            self.s.set_agent(aid, **upd)
            self.s.event(aid, "system", "settings for the next turn: " + (", ".join(f"{k} {v}" for k, v in upd.items())
                                                                           or "unchanged"))
        elif a["mode"] == "terminal":
            self.t.relaunch(aid, upd, bool(b.get("confirm")))
            if carry:  # waits in the queue until the new CLI is at its prompt
                self.s.enqueue(aid, carry, frm="owner", idem=f"carry:{aid}:{a.get('session_id')}")
                self.s.event(aid, "system", f"moved from {a['provider']} to {upd['provider']} ({upd['account']}); "
                                            "a new conversation, with a carry-over note")
        else:
            raise ValueError("this agent runs in a tmux pane the switchboard does not own; adopt it first")
        return self.agent_view(self.s.agent(aid))

    def _carry_over(self, a, prov):
        """What a new conversation on another provider needs from the old one: where it is, and how it ended."""
        path = self.transcript_of(a)
        tail = []
        if path:
            try:
                for e in transcript.read_chat(path, a["provider"], limit=12)["entries"]:
                    if e["role"] in ("user", "assistant"):
                        tail.append(f"[{e['role']}] " + " ".join((e.get("text") or "").split())[:700])
            except Exception:
                pass
        return (f"Switchboard: the owner moved you, agent '{a['id']}', from {a['provider']} to {prov}, so this is a new "
                f"conversation. Your previous one is on disk at {path or '(not found)'}; read it if you need more than "
                "the end of it below, then carry on with the work where it stopped. Its last exchanges:\n\n"
                + ("\n\n".join(tail[-8:]) or "(none recorded)"))

    def resume_session(self, b):
        """Make a past session an agent (or find the agent it already is). With no matching project, a new
        project is made for it."""
        sid = (b.get("session_id") or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        x = self.ix.find(sid)
        if not x:
            raise LookupError(f"session {sid}")
        a = self.s.one("SELECT * FROM agents WHERE session_id=? AND gone=0", (x["id"],))
        if a:
            return {"agent": self.agent_view(a), "created": False, "created_project": False}
        cwd = x["cwd"] or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            raise ValueError(f"the session ran in {cwd}, which no longer exists; it can only be resumed from there")
        label = " ".join((b.get("title") or x["title"] or x["first_ask"] or "").split())
        pid, made = b.get("project"), False
        if pid and not self.s.project(pid):
            raise ValueError(f"unknown project {pid}")
        if not pid:
            pid = self.project_for(cwd)
        if pid == "unsorted":
            home = os.path.realpath(os.path.expanduser("~"))
            dirname = os.path.basename(cwd.rstrip("/")) if os.path.realpath(cwd) not in (home, "/") else ""
            name = (label[:60] if not dirname else dirname) or f"session {x['id'][:8]}"
            base = discovery.slug(name)[:32].strip("-") or "session"
            pid, n = base, 2
            while self.s.project(pid):
                pid, n = f"{base}-{n}", n + 1
            # a home-directory session gets no cwd rule: it would claim every unmatched session
            self.s.upsert_project({"id": pid, "name": name, "goal": label[:200],
                                   "next_step": "", "match": {"cwd": [cwd]} if dirname else {}})
            made = True
        agent = self.create_agent({"provider": x["provider"], "project": pid, "cwd": cwd, "session_id": x["id"],
                                   "title": b.get("title") or (label[:40] if label else x["id"][:8]),
                                   "account": b.get("account"), "model": b.get("model")})
        self.s.event(agent["id"], "system", f"resumed past session {x['id']} ({x['provider']}, last used {x['last_ts']})")
        return {"agent": agent, "created": True, "created_project": made}

    def clear_chat(self, aid):
        """Start the Switchboard chat over: stop a running turn, drop unsent messages, forget the session."""
        a = self.s.agent(aid)
        if not a:
            raise LookupError(aid)
        if a["mode"] != "managed":
            raise ValueError("type /clear in that agent's terminal; it follows the new session by itself")
        if self.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state IN ('delivering','delivered')", (aid,)):
            self.r.interrupt(aid, note="cleared by the owner")
        self.s.x("UPDATE messages SET state='interrupted', error='cleared by the owner', finished_at=COALESCE("
                 "finished_at, ?) WHERE to_agent=? AND state IN ('queued','held','failed')", (now(), aid))
        memory.session_ended(self, a, a["session_id"], "cleared by the owner")
        self.s.set_agent(aid, session_id=None, context_tokens=0, state="idle", last_text="")
        self.s.event(aid, "system", "conversation cleared by the owner")
        return self.agent_view(self.s.agent(aid))

    # ---------- shared project context (pulled on demand, one project only) ----------
    def transcript_of(self, a):
        if not a.get("session_id"):
            return None
        return discovery.transcript_path(a["provider"], a["session_id"])

    def context_scope(self, viewer, pid=None, aid=None, read=False):
        """The project a request may touch. An agent acts only in its own project; the owner in any. read=True is a
        request that only reads context: it also passes for a project the owner let the agent's project read."""
        me = self.s.agent(viewer) if viewer and viewer != "owner" else None
        if aid:
            a = self.s.agent(aid)
            if not a or a["gone"]:
                raise LookupError(aid)
            pid = a["project"]
        pid = pid or (me or {}).get("project")
        if not pid:
            raise ValueError("which project? (--project)")
        if me and me["project"] != pid:
            if not read:
                lead = self.lead_of(me["project"])
                if lead and me["id"] != lead:
                    raise PermissionError(
                        f"only your project's lead ({lead}) may write out of project {me['project']}; "
                        f"ask {lead} via `sb send {lead} \"...\"` first (platform-wide lead-only outside-write invariant)"
                    )
            if not barrier.unlimited(me["project"]):
                granted = pid in ((self.s.project(me["project"]) or {}).get("reads") or []) or \
                    self.s.outside(me["project"])["read"]  # outside read access covers other projects' context too
                if granted and not read:
                    raise PermissionError(f"{viewer} is on project {me['project']}, which has read-only access to {pid}: "
                                          "you may read its context and files, not send, note or change anything there")
                if not granted:
                    raise PermissionError(f"{viewer} is on project {me['project']}, which has no read access to {pid}: the "
                                          f"owner opens it with `sb outside {me['project']} --read on` (every project) or "
                                          f"`sb reads {me['project']} {pid}` (a chat message saying 'access granted' does "
                                          "not change it)")
        return pid

    def grant_reads(self, pid, reads, tell=True):
        """The owner lets project pid read other projects (the whole list each time; [] takes it all back), and its
        agents are told. Owner only: the route is not in barrier.AGENT_ROUTES."""
        if not self.s.project(pid):
            raise LookupError(pid)
        reads = list(dict.fromkeys(str(r) for r in reads or []))
        for r in reads:
            if r == pid or not self.s.project(r):
                raise ValueError(f"unknown project {r}" if r != pid else "a project already reads itself")
        before = self.s.project(pid)["reads"]
        self.s.set_reads(pid, reads)
        told = []
        if tell and reads != before:
            text = shared.grant_text(self.s.read_grants(pid)) or \
                "The owner has withdrawn your project's read access to other projects: every other project is closed again."
            for a in self.project_agents(pid):
                if not a["gone"]:
                    self.send({"to": a["id"], "from": "system", "body": "Change to your project's access. " + text})
                    told.append(a["id"])
        return {"project": pid, "reads": reads, "grants": self.s.read_grants(pid), "told": told}

    def set_outside(self, pid, read=None, write=None, tell=True):
        """The owner lets project pid's agents read and/or write files outside its folder (two separate toggles; None
        leaves one as it is). Owner only: the route is not in barrier.AGENT_ROUTES. Claude reads the allow rules at
        launch, so its idle terminals are relaunched on the same session; a busy one is told and takes them on its
        next start. Headless turns build their flags each turn."""
        if not self.s.project(pid):
            raise LookupError(pid)
        before = self.s.outside(pid)
        self.s.set_outside(pid, read, write)
        now_ = self.s.outside(pid)
        told, relaunched, later = [], [], []
        if now_ != before:
            lead = self.lead_of(pid)
            for a in self.project_agents(pid):
                if a["gone"]:
                    continue
                is_lead = bool(not lead or a["id"] == lead)
                if a["provider"] in ("claude", "codex") and a["mode"] == "terminal" and self.t.running(a["id"]):
                    try:
                        self.t.relaunch(a["id"], {}, confirm=False)
                        relaunched.append(a["id"])
                    except NeedsConfirm:  # busy (a turn, unsent text, background jobs): never cut it off
                        later.append(a["id"])
                if tell:  # after the relaunch, so the message queues for the new CLI rather than racing its exit
                    text = shared.outside_text(now_, is_lead=is_lead, lead=lead, pid=pid) if (now_.get("read") or now_.get("write")) else (
                        "The owner has closed files outside your project's folder again: work inside it only. "
                    )
                    self.send({"to": a["id"], "from": "system", "body": "Change to your project's access. " + text.strip()
                               + (" It takes effect for your file tools the next time your CLI starts." if a["id"] in later else "")})
                    told.append(a["id"])
        return {"project": pid, **now_, "told": told, "relaunched": relaunched, "next_start": later}

    def homeless(self, pid):
        """An agent with no real project yet (unsorted, or its project was removed) may be given one."""
        return not pid or pid == "unsorted" or not self.s.project(pid)

    def check_cross_project(self, frm, target):
        """Only the owner may address agents across project boundaries."""
        self.s.check_message_scope(frm or "owner", target)

    def assign_project(self, aid, pid):
        """Give an unsorted agent its project. Agents never move between real projects: pulling one project's agent
        into another mixes their work; projects are isolated."""
        a = self.s.agent(aid)
        pid = pid or "unsorted"
        if pid == a["project"]:
            return
        if pid != "unsorted" and not self.s.project(pid):
            raise ValueError(f"unknown project {pid}")
        if not self.homeless(a["project"]):
            raise PermissionError(f"{aid} belongs to project {a['project']}; agents never move between projects. To "
                                  "work here, start an agent "
                                  "on this project.")
        self.s.set_agent(aid, project=pid, project_pinned=1)
        self.s.event(aid, "system", f"assigned to project {pid}")

    def terminal_replied(self, agent, m, reply):
        # Terminal senders read replies with sb send --wait / sb status.
        pass

    def project_agents(self, pid):
        return [a for a in self.s.agents() if a["project"] == pid and a.get("role") != "desk"
                and discovery.transcript_format(a["provider"]) and not a.get("ghost")]  # a ghost shares nothing

    def project_context(self, pid, viewer=None, notes=12, *, viewer_verified=True):
        pid = self.context_scope(viewer, pid, read=True)
        mine = (self.s.agent(viewer) or {}).get("project") if viewer and viewer != "owner" else None
        use = self.handoff.cached_usage()
        out = []
        for a in self.project_agents(pid):
            red = collar.is_redacted(self, a["id"], viewer, verified=viewer_verified)
            if red:
                asked, said = collar.REDACTED_MARKER, collar.REDACTED_MARKER
            else:
                asked, said = shared.last_exchange(self.transcript_of(a), a["provider"])
            ex = self.agent_exhausted(a, use=use)
            if red and ex:
                ex = exhausted.redact(ex)
            out.append({"id": a["id"], "title": a["title"], "provider": a["provider"], "model": a["model"],
                        "state": self.t.status(a)["state"], "last_activity": a["last_activity"],
                        "exhausted": ex,
                        "forked_from": (json.loads(a.get("fork_from") or "null") or {}).get("agent"),
                        "asked": asked, "said": said, "you": a["id"] == viewer})
        notes = self.s.q("SELECT * FROM notes WHERE project=? ORDER BY id DESC LIMIT ?",
                         (pid, max(0, min(int(notes), 200))))
        notes_out = []
        for n in reversed(notes):
            row_n = {**n, "kind": n.get("kind") or "note",
                     "audit_weight": 0 if (n.get("kind") or "note") == "ethnographic" else None}
            if row_n.get("agent") and collar.is_redacted(self, row_n.get("agent"), viewer, verified=viewer_verified):
                row_n["text"] = collar.REDACTED_MARKER
                row_n["redacted"] = True
            notes_out.append(row_n)
        eth_out = []
        for en in shared.ethnographic_notes(self.s, pid, limit=20):
            if en.get("agent") and collar.is_redacted(self, en.get("agent"), viewer, verified=viewer_verified):
                eth_out.append({**en, "text": collar.REDACTED_MARKER, "redacted": True})
            else:
                eth_out.append(en)
        return {"project": pid, "agents": out, "notes": notes_out,
                "ethnographic_notes": eth_out,
                "read_only": bool(mine and mine != pid),
                "notes_total": self.s.one("SELECT COUNT(*) n FROM notes WHERE project=?", (pid,))["n"],
                "memory": memory.flag(self.s, pid), "reads": [g["id"] for g in self.s.read_grants(pid)]}

    def agent_context(self, aid, viewer=None, n=12, tools=False, *, viewer_verified=True):
        self.context_scope(viewer, aid=aid, read=True)
        a = self.s.agent(aid)
        if collar.is_redacted(self, aid, viewer, verified=viewer_verified):
            return {"agent": aid, "project": a["project"], "text": collar.REDACTED_MARKER, "redacted": True}
        return {"agent": aid, "project": a["project"], "text": shared.digest(self.transcript_of(a), a["provider"],
                                                                              max(1, min(int(n), 200)), tools)}

    def context_search(self, pid, q, viewer=None, limit=20, *, viewer_verified=True):
        pid = self.context_scope(viewer, pid, read=True)
        agents = self.project_agents(pid)
        all_paths = [p for p in (self.transcript_of(a) for a in agents) if p]
        srcs = [(a["id"], self.transcript_of(a), a["provider"])
                for a in agents if not collar.is_redacted(self, a["id"], viewer, verified=viewer_verified)]
        past = memory.past_sources(self.s, pid, all_paths)  # conversations cleared since
        srcs += [s for s in past if not collar.is_redacted(self, s[0].split(" ", 1)[0], viewer, verified=viewer_verified)]
        return {"project": pid, "hits": shared.search(srcs, q, max(1, min(int(limit), 100)))}

    def add_note(self, b):
        frm = b.get("from") or "owner"
        with collar._COLLAR_LOCK:
            collar.check_egress(self, frm, "note", byte_len=len(str(b.get("text") or "").encode("utf-8")))
            explicit = "ethnographic" if b.get("ethnographic") else b.get("kind")
            kind = shared.detect_note_kind(b.get("text"), explicit_kind=explicit)
            text = shared.normalize_note_text(b.get("text"), kind=kind)
            pid = self.context_scope(frm, b.get("project"))
            self.s.x("INSERT INTO notes(project,agent,kind,text,created_at) VALUES(?,?,?,?,?)",
                     (pid, frm, kind, text, now()))
        if kind == "ethnographic" and frm == "owner":
            try:
                fieldnotes.maybe_append_from_owner(self, pid, text, require_prefix=False)
            except Exception:
                pass
        return self.project_context(pid)

    def summon(self, b):
        """A side agent beside one of the project's agents: the owner's /btw with a whole agent behind it.
        fork=True copies the source's conversation (Claude --fork-session, codex fork); otherwise the new agent
        starts fresh and pulls the source's context with `sb context` when it needs it."""
        src = self.s.agent(b.get("beside") or "")
        task = (b.get("task") or "").strip()
        if not src or src["gone"] or src["provider"] not in PROVIDERS or src["provider"] == "shell":
            raise ValueError("beside must be an agent (not a shell)")
        if not task:
            raise ValueError("task is required")
        collar.check_egress(self, b.get("from"), "summon", byte_len=len(task.encode("utf-8")))
        self.check_cross_project(b.get("from"), src)
        if bool(b.get("fork")) and collar.is_redacted(self, src["id"], None, verified=False):
            raise PermissionError("cannot fork a blinded/collared agent session")
        fork = bool(b.get("fork")) and bool(src.get("session_id")) and src["provider"] in ("claude", "codex")  # the others cannot fork
        if fork and not self.transcript_of(src):
            fork = False  # nothing said yet: there is nothing to copy
        a = self.create_agent({"provider": src["provider"], "project": src["project"], "cwd": src["cwd"],
                               "title": b.get("title") or f"{src['title'] or src['id']} side",
                               "account": b.get("account") or src["account"],
                               "model": b.get("model") or src["model"], "permission_mode": src.get("permission_mode"),
                               "effort": src.get("effort")})
        if fork:
            self.s.set_agent(a["id"], fork_from=json.dumps({"agent": src["id"], "session": src["session_id"]}),
                             session_id=str(uuid.uuid4()) if src["provider"] == "claude" else None)
            prompt = (f"[Side task from the owner. You are a fork of {src['id']}'s conversation; {src['id']} keeps "
                      f"working separately.]\n\n{task}")
        else:
            prompt = (f"[The owner summoned you beside {src['id']} on project {src['project']}. When you need to know "
                      f"what it is doing, pull it: `sb context {src['id']}` (add --n 30 or --tools for more).]\n\n{task}")
        self.s.enqueue(a["id"], prompt, frm=b.get("from") or "owner", idem=b.get("idem"))
        self.s.event(a["id"], "system", f"summoned beside {src['id']}" + (" (forked its conversation)" if fork else ""))
        return {"agent": self.agent_view(self.s.agent(a["id"])), "forked": fork}

    # ---------- sources ----------
    def probe_sources(self):
        for p in self.s.projects():
            out = []
            for src in p.get("sources") or []:
                try:
                    out.append(sources.probe(src))
                except Exception as e:
                    out.append({"kind": src.get("kind"), "label": src.get("label"), "path": src.get("path"),
                                "ok": False, "summary": f"probe error: {e}", "lines": [], "mtime": None})
            self.source_cache[p["id"]] = out

    # ---------- loops ----------
    def loop(self, fn, every):
        while not self.stop_flag.is_set():
            try:
                fn()
            except Exception:
                traceback.print_exc()
            self.stop_flag.wait(every)

    def delivery(self):
        self.r.tick()
        self.r.poll_panes()
        self.convert_managed()
        fleet.tick(self)

    def terminal_tick(self):
        self.t.tick()

    def fleet_tick(self):
        """Probe every host (docs/FLEET.md); track jobs, chains, autopilot, queues; retry pending HALT."""
        hosts.tick(self)
        jobs.tick(self)
        chains.tick(self)
        autopilot.tick(self)
        local_checks.tick(self)
        queues.tick(self)
        seal.tick(self)
        collapse.tick(self)
        boardwatch.tick(self)
        hosts.retry_pending_halt(self)

    def refresh_replies(self):
        """Newest assistant message per agent, straight from its transcript (both modes). Skips unchanged files."""
        for a in self.s.agents():
            if not a["session_id"]:
                continue
            path = discovery.transcript_path(a["provider"], a["session_id"])
            if not path:
                continue
            try:
                st = os.stat(path)
                fsig = (path, st.st_size, st.st_mtime_ns)
            except OSError:
                fsig = None  # hermes: not a file; check each pass
            if fsig is not None and self._reply_checked.get(a["id"]) == fsig:
                continue
            text, ts = transcript.last_reply(path, a["provider"])
            if fsig is not None:
                self._reply_checked[a["id"]] = fsig
            if ts and ts != a.get("last_reply_at"):
                self.s.set_agent(a["id"], last_reply_at=ts, last_text=text[-400:])
            if a.get("project") and not a.get("ghost") and not collar.is_redacted(self, a["id"], None):
                try:
                    for txt in shared.capture_ethnographic_from_transcript(self.s, a["project"], path, a["provider"]):
                        fieldnotes.maybe_append_from_owner(self, a["project"], txt, require_prefix=True, agent_id=a["id"])
                except Exception:
                    pass
                try:
                    oofda.capture_oofda_from_transcript(self.s, a["project"], path, a["provider"], agent_id=a["id"])
                except Exception:
                    pass
                try:
                    oodpfa.capture_oodpfa_from_transcript(self.s, a["project"], path, a["provider"], agent_id=a["id"])
                except Exception:
                    pass
            # /model inside the terminal: look again whenever the transcript grows, since the switch itself
            # writes no reply and the tag (and any relaunch's --model) must follow it at once
            sig = (path, fsig[1]) if fsig is not None else (path, ts)
            if self._model_checked.get(a["id"]) != sig and a["mode"] == "terminal" and a.get("role") != "desk":
                self._model_checked[a["id"]] = sig
                m = discovery.last_model(path, a["provider"])
                if m and m != a.get("model"):
                    self.s.set_agent(a["id"], model=m)
                    self.s.event(a["id"], "system", f"model is now {m} (changed in the terminal)")

    def agent_trace(self, aid):
        a = self.s.agent(aid)
        if not a:
            raise KeyError(aid)
        if a["provider"] not in ("claude", "codex"):
            return {"unsupported": f"no context view for {a['provider']} agents yet"}
        path = a["session_id"] and discovery.transcript_path(a["provider"], a["session_id"], a["account"])
        if not path:
            return {"empty": "this agent has no conversation yet"}
        v = self.traces.view(path, a["provider"])
        v["window"] = v["window"] or a.get("context_window")
        v["agent"] = {"id": aid, "title": a.get("title") or aid, "project": a["project"], "model": a.get("model")}
        return v

    def refresh_usage(self):
        now_t = time.time()
        since = now_t - 86400
        for a in self.s.agents():
            if not a["session_id"]:
                continue
            path = discovery.transcript_path(a["provider"], a["session_id"])
            if not path:
                continue
            try:
                st = os.stat(path)
                fsig = (path, st.st_size, st.st_mtime_ns)
            except OSError:
                fsig = None
            prev_u = self._usage_checked.get(a["id"])
            if fsig is not None and prev_u and prev_u[:3] == fsig and now_t - prev_u[3] < 600:
                continue  # unchanged transcript: avoid re-scanning large logs every 30s (still rolls 24h every 10m)
            u = transcript.usage_stats(path, a["provider"], since)
            if fsig is not None:
                self._usage_checked[a["id"]] = (*fsig, now_t)
            upd = {"context_tokens": u["context_tokens"], "context_window": u["context_window"],
                   "tokens_24h": u["tokens_24h"]}
            prev = json.loads(a.get("last_turn") or "null")
            if u["last_turn"] and not (prev and prev.get("cost_usd") is not None and
                                       epoch(prev.get("at")) >= epoch(u["last_turn"]["at"]) - 5):
                upd["last_turn"] = json.dumps(u["last_turn"])
            self.s.set_agent(a["id"], **upd)

    def start(self, host=None, port=None):
        """Bind listening socket FIRST (when `port` is given), then reconcile orphaned sweeps/claims and start loops.

        V7-S2-02: never invokes `recover_orphaned_claims()` unless this hub actually bound a listening socket.
        """
        srv = None
        if port is not None:
            srv = ThreadingHTTPServer((host or "127.0.0.1", port), make_handler(self))
            self.http = srv
            self._http_bound = True
        try:
            if self._http_bound:
                getattr(self, "sweeps", spawner.SWEEPS).reconcile_orphaned()
                try:
                    self.omni.recover_orphaned_claims()
                except Exception:
                    pass
            if os.environ.get("SB_DISCOVER") == "0":  # do not list Claude/Codex sessions started outside Switchboard
                self.sync_observed = lambda: None
            for fn, every in ((self.refresh_usage, 30), (self.delivery, 1.5), (self.sync_observed, 30), (self.probe_sources, 180),
                              (self.terminal_tick, 1.0), (self.refresh_replies, 5), (accounts.poll, 120),
                              (accounts.poll_if_changed, 15),
                              (lambda: credits.tick(self), credits.TTL_S),
                              (self.handoff.tick, 3), (self.gather_tick, 3), (self.quota_tick, 60),
                              (lambda: inbox.expire(self), 60), (self.omni.poll_watches, 1.5), (lambda: helpers.tick(self), 5),
                              (self.index_sessions, 300), (self.fleet_tick, hosts.PROBE_S),
                              (lambda: memory.tick(self), 5), (lambda: memory.idle_sweep(self), memory.IDLE_EVERY_S),
                              (lambda: retention.sweep(self), retention.EVERY_S), (lambda: fleet.work_nudge(self), 600),
                              (lambda: orphans.tick(self), orphans.TICK_EVERY_S),
                              (self.insights.tick, 30), (lambda: leasedecay.tick(self), leasedecay.EVERY_S)):
                threading.Thread(target=self.loop, args=(fn, every), daemon=True).start()
            self.vast.start_loop()
        except Exception:
            if srv is not None:
                self._http_bound = False
                self.http = None
                srv.server_close()
            raise
        return srv

    def stop(self):
        """Stop background loops and mark this hub unbound."""
        self._http_bound = False
        self.stop_flag.set()
        srv = self.http
        self.http = None
        if srv is not None:
            try:
                srv.server_close()
            except OSError:
                pass

    # ---------- views ----------
    def lead_of(self, pid, proj=None, agents=None, seat_info=None, stored_all=None):
        p = proj if proj is not None else (self.s.project(pid) if pid else None)
        by_id = {a["id"]: a for a in agents} if agents is not None else None
        if p and p.get("lead"):
            la = by_id.get(p["lead"]) if by_id is not None else self.s.agent(p["lead"])
            if la and la.get("gone") is False:
                return p["lead"]
        if p:  # the project's Lead Opus seat (switchboard/nodes.py), when an agent holds it
            st = seat_info if seat_info is not None else nodes.seats(self, pid, agents=agents, stored_all=stored_all, proj=p)
            seat = next((s["agent"] for s in st["seats"] if s["role"] == "lead"), None)
            if seat:
                return seat
        # no lead set: the most recently used agent of the project's highest model class answers for it, so a
        # message addressed to the project always lands (an unpaused agent before a paused one)
        pool = agents if agents is not None else self.s.agents()
        mine = [a for a in pool if a["project"] == pid and not a.get("gone") and a["provider"] != "shell"
                and a.get("role") not in ("desk", "helper") and a.get("mode") != "observed" and not a.get("ghost")]
        if not mine:
            return None
        held = set(((stored_all or {}).get(pid) or {}).get(nodes.RESERVE) or ()) if stored_all is not None else nodes.reserved(self, pid)
        mine = [a for a in mine if a["id"] not in held] or mine
        cls = lambda a: helpers.rank(a.get("model")) or (3 if a["provider"] != "claude" else 0)
        use = self.handoff.cached_usage()
        return max(mine, key=lambda a: (not a.get("paused"), not bool(self.agent_exhausted(a, use=use)), cls(a),
                                        a.get("last_activity") or "", a.get("created_at") or ""))["id"]

    def agent_exhausted(self, a, use=None):
        """Unified out-of-tokens / out-of-context state for one agent, or None when healthy."""
        return exhausted.status(self, a, use=use)

    def register_agent_pid(self, aid, pid, start_time=None):
        """Record a live hub-launched process `(pid, start_time_ticks)` for `aid` (never the hub's own PID)."""
        p = int(pid)
        if p <= 1 or p == os.getpid():
            raise ValueError("cannot register invalid or hub PID")
        if not aid or aid in ("owner", "system") or not self.s.agent(aid):
            raise LookupError(str(aid))
        st = barrier._proc_start_time(p) if start_time is None else int(start_time)
        if st is None:
            raise ValueError(f"cannot determine process start_time for PID {p}")
        self._agent_pids[p] = (aid, int(st))

    def unregister_agent_pid(self, pid):
        self._agent_pids.pop(int(pid), None)

    def live_agent_pids(self):
        """Return `{pid: (agent_id, start_time_ticks)}` for live hub-recorded processes verified against
        `/proc/<pid>/stat` starttime; prunes stale or reused PIDs (F02)."""
        own = os.getpid()
        pids = {}
        for p, rec in list(getattr(self, "_agent_pids", {}).items()):
            if not isinstance(rec, (tuple, list)) or len(rec) != 2:
                self._agent_pids.pop(p, None)
                continue
            aid, rec_st = rec
            live_st = barrier._proc_start_time(p) if (p and int(p) != own) else None
            if live_st is not None and rec_st is not None and int(live_st) == int(rec_st):
                ag = self.s.agent(aid)
                if ag and not ag.get("gone") and ag.get("provider") != "shell":
                    pids[int(p)] = (aid, int(rec_st))
                else:
                    self._agent_pids.pop(p, None)
            else:
                self._agent_pids.pop(p, None)
        for aid, term in list((getattr(self.t, "terms", None) or {}).items()):
            ag = self.s.agent(aid)
            if not ag or ag.get("gone") or ag.get("provider") == "shell":
                continue
            st = getattr(term, "state", None) or {}
            for pk, sk in (("holder_pid", "holder_start"), ("pid", "pid_start")):
                p, rec_st = st.get(pk), st.get(sk)
                if p and rec_st is not None and int(p) != own:
                    live_st = barrier._proc_start_time(int(p))
                    if live_st is not None and int(live_st) == int(rec_st):
                        pids[int(p)] = (aid, int(rec_st))
        try:
            for r in self.s.q(
                "SELECT id, to_agent, pid, pid_start FROM messages WHERE state='delivering' AND pid IS NOT NULL"
            ):
                p, rec_st, aid = r.get("pid"), r.get("pid_start"), r.get("to_agent")
                if p and rec_st is not None and int(p) != own and aid:
                    live_st = barrier._proc_start_time(int(p))
                    if live_st is not None and int(live_st) == int(rec_st):
                        ag = self.s.agent(aid)
                        if ag and not ag.get("gone") and ag.get("provider") != "shell":
                            pids[int(p)] = (aid, int(rec_st))
        except Exception:
            pass
        return pids

    _SAFE_QUEUE_REASONS = frozenset({
        "the agent is paused; unpause it to deliver",
        "the project is paused; unpause it to deliver",
        "auto-clearing its context; typed once the new session starts",
        "moving to another account",
        "waiting for input",
        "no input box found on the agent's screen",
        "slash command waits for an idle prompt",
        "the agent is in a turn",
        "unsent text in its composer",
        "its screen just changed; typing once it holds still for 1.5 s",
    })

    @classmethod
    def _redact_queue_reason(cls, qr_text):
        """Scrub terminal-captured or dynamic queue_reason text on redacted panels including BLIND_UI (F07)."""
        if not qr_text:
            return None
        if qr_text in cls._SAFE_QUEUE_REASONS:
            return qr_text
        if qr_text.startswith("unsent text in its composer"):
            return "unsent text in its composer"
        if qr_text.startswith("out of context:"):
            return f"out of context: {collar.REDACTED_MARKER}"
        if qr_text.startswith("out of tokens:"):
            return f"out of tokens: {collar.REDACTED_MARKER}"
        if qr_text.startswith("the CLI ") and qr_text.endswith("; answer it in the terminal"):
            return "waiting for input"
        return collar.REDACTED_MARKER

    def _media_access_error(self, meta, *, viewer=None, viewer_verified=False, me=None):
        """Shared source-panel & project authorization check for GET /api/media/<id> and POST /api/media/<id>/save (F15b)."""
        if not isinstance(meta, dict):
            return "media metadata unavailable"
        uploaded_by = meta.get("uploaded_by")
        scope_ag = meta.get("scope")
        agent_ag = meta.get("agent")
        caller_is_owner = (viewer is None or viewer == "owner") and not viewer_verified and me is None
        if (not isinstance(uploaded_by, str) or not uploaded_by.strip()) and (
            collar.has_any_active(self) or not caller_is_owner
        ):
            return "media lacks trusted uploader attribution"
        for cand in (uploaded_by, scope_ag, agent_ag):
            if cand and cand not in ("owner", "system", "omni"):
                if collar.is_redacted(self, cand, viewer, verified=viewer_verified):
                    return "media redacted by panel collar"
        if me and not barrier.unlimited(me["project"]):
            projs = set()
            mproj = meta.get("project")
            if mproj and mproj not in ("unsorted",):
                projs.add(mproj)
            for cand in (uploaded_by, scope_ag, agent_ag):
                if cand and cand not in ("owner", "system", "omni"):
                    ag_c = self.s.agent(cand)
                    if ag_c and ag_c.get("project"):
                        projs.add(ag_c["project"])
            if not projs:
                return "media lacks verifiable project attribution"
            if me["project"] not in projs:
                reads_m = set((self.s.project(me["project"]) or {}).get("reads") or [])
                if not (projs & reads_m):
                    return "media belongs to another project"
        return None

    def upload_access_error(self, uid, *, viewer=None, viewer_verified=False, me=None):
        """Shared fail-closed provenance, project, and collar check for upload downloads and prompt builders (F15a, V5-S2-03).
        Must run inside `collar._COLLAR_LOCK` (re-entrant)."""
        with collar._COLLAR_LOCK:
            umeta, meta_status = upload_meta_checked(uid)
            if meta_status != "ok":
                return "upload lacks verifiable provenance metadata"
            owner_ag = umeta.get("agent_id")
            meta_proj = umeta.get("project_id")
            ulinks = list(umeta.get("links") or [])
            if not isinstance(owner_ag, str) or not owner_ag.strip():
                return "upload lacks verifiable agent attribution"
            if owner_ag not in ("owner", "system") and not self.s.agent(owner_ag):
                return "upload agent attribution could not be verified"
            try:
                mrows = self.s.q(
                    "SELECT id, from_agent, to_agent FROM messages WHERE attachments LIKE ?",
                    (f'%"{uid}"%',),
                )
            except Exception:
                return "failed to verify upload message provenance"
            if me and not barrier.unlimited(me["project"]):
                projs = set()
                if meta_proj:
                    projs.add(meta_proj)
                if owner_ag not in ("owner", "system"):
                    ag_o = self.s.agent(owner_ag)
                    if ag_o and ag_o.get("project"):
                        projs.add(ag_o["project"])
                for r_u in mrows:
                    for k_u in ("from_agent", "to_agent"):
                        aid_u = r_u.get(k_u)
                        if aid_u and aid_u not in ("owner", "system"):
                            ag_u = self.s.agent(aid_u)
                            if ag_u and ag_u.get("project"):
                                projs.add(ag_u["project"])
                for lk in ulinks:
                    if lk.get("project_id"):
                        projs.add(lk["project_id"])
                if not projs:
                    return "upload lacks verifiable project attribution"
                if me["project"] not in projs:
                    reads_u = set((self.s.project(me["project"]) or {}).get("reads") or [])
                    if not (projs & reads_u):
                        return "upload belongs to another project"
            if owner_ag not in ("owner", "system"):
                if collar.is_redacted(self, owner_ag, viewer, verified=viewer_verified):
                    return "attachment redacted by panel collar"
            for r_u in mrows:
                to_u, frm_u = r_u.get("to_agent"), r_u.get("from_agent")
                if to_u and collar.is_redacted(self, to_u, viewer, verified=viewer_verified):
                    return "attachment redacted by panel collar"
                if (frm_u and frm_u not in ("owner", "system")
                        and collar.is_redacted(self, frm_u, viewer, verified=viewer_verified)
                        and not (viewer_verified and to_u == viewer)):
                    return "attachment redacted by panel collar"
            for lk in ulinks:
                to_u, frm_u = lk.get("to"), lk.get("from")
                if to_u and collar.is_redacted(self, to_u, viewer, verified=viewer_verified):
                    return "attachment redacted by panel collar"
                if (frm_u and frm_u not in ("owner", "system")
                        and collar.is_redacted(self, frm_u, viewer, verified=viewer_verified)
                        and not (viewer_verified and to_u == viewer)):
                    return "attachment redacted by panel collar"
            return None

    # F04-AUDIT-REDACTION: exact fixed route templates (never echo caller-supplied segments in identifier positions).
    _AUDIT_ROUTE_PATTERNS = (
        (re.compile(r"/api/auth"), "/api/auth"),
        (re.compile(r"/api/uploads"), "/api/uploads"),
        (re.compile(r"/api/uploads/[^/]+"), "/api/uploads/<id>"),
        (re.compile(r"/api/omni/upload"), "/api/omni/upload"),
        (re.compile(r"/api/omni/transcribe"), "/api/omni/transcribe"),
        (re.compile(r"/api/omni/prompt"), "/api/omni/prompt"),
        (re.compile(r"/api/omni/cancel"), "/api/omni/cancel"),
        (re.compile(r"/api/omni/state"), "/api/omni/state"),
        (re.compile(r"/api/omni/stream"), "/api/omni/stream"),
        (re.compile(r"/api/omni/health"), "/api/omni/health"),
        (re.compile(r"/api/media/[^/]+"), "/api/media/<id>"),
        (re.compile(r"/api/media/[^/]+/save"), "/api/media/<id>/save"),
        (re.compile(r"/api/messages"), "/api/messages"),
        (re.compile(r"/api/messages/[^/]+"), "/api/messages/<id>"),
        (re.compile(r"/api/messages/[^/]+/cancel"), "/api/messages/<id>/cancel"),
        (re.compile(r"/api/messages/[^/]+/retry"), "/api/messages/<id>/retry"),
        (re.compile(r"/api/agents"), "/api/agents"),
        (re.compile(r"/api/agents/[^/]+"), "/api/agents/<id>"),
        (re.compile(r"/api/agents/[^/]+/interrupt"), "/api/agents/<id>/interrupt"),
        (re.compile(r"/api/agents/[^/]+/clear"), "/api/agents/<id>/clear"),
        (re.compile(r"/api/agents/[^/]+/compact"), "/api/agents/<id>/compact"),
        (re.compile(r"/api/agents/[^/]+/relaunch"), "/api/agents/<id>/relaunch"),
        (re.compile(r"/api/agents/[^/]+/start"), "/api/agents/<id>/start"),
        (re.compile(r"/api/agents/[^/]+/stop"), "/api/agents/<id>/stop"),
        (re.compile(r"/api/agents/[^/]+/account"), "/api/agents/<id>/account"),
        (re.compile(r"/api/agents/[^/]+/choose"), "/api/agents/<id>/choose"),
        (re.compile(r"/api/agents/[^/]+/use-credits"), "/api/agents/<id>/use-credits"),
        (re.compile(r"/api/agents/[^/]+/recap/seen"), "/api/agents/<id>/recap/seen"),
        (re.compile(r"/api/agents/[^/]+/collar/break-glass"), "/api/agents/<id>/collar/break-glass"),
        (re.compile(r"/api/agents/[^/]+/collar/release"), "/api/agents/<id>/collar/release"),
        (re.compile(r"/api/projects"), "/api/projects"),
        (re.compile(r"/api/projects/[^/]+"), "/api/projects/<id>"),
        (re.compile(r"/api/projects/[^/]+/queue"), "/api/projects/<id>/queue"),
        (re.compile(r"/api/projects/[^/]+/queue/claim"), "/api/projects/<id>/queue/claim"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+"), "/api/projects/<id>/queue/<id>"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/start"), "/api/projects/<id>/queue/<id>/start"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/heartbeat"), "/api/projects/<id>/queue/<id>/heartbeat"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/done"), "/api/projects/<id>/queue/<id>/done"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/fail"), "/api/projects/<id>/queue/<id>/fail"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/cancel"), "/api/projects/<id>/queue/<id>/cancel"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/pause"), "/api/projects/<id>/queue/<id>/pause"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/resume"), "/api/projects/<id>/queue/<id>/resume"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/release"), "/api/projects/<id>/queue/<id>/release"),
        (re.compile(r"/api/projects/[^/]+/queue/[^/]+/retry"), "/api/projects/<id>/queue/<id>/retry"),
        (re.compile(r"/api/projects/[^/]+/obs-indist"), "/api/projects/<id>/obs-indist"),
        (re.compile(r"/api/projects/[^/]+/obs-indist/(?:wake-brief|dry-run|submit|config)"), "/api/projects/<id>/obs-indist/action"),
        (re.compile(r"/api/projects/[^/]+/obs-indist/[^/]+/(?:resolve|withdraw)"), "/api/projects/<id>/obs-indist/<id>/action"),
        (re.compile(r"/api/projects/[^/]+/local-checks"), "/api/projects/<id>/local-checks"),
        (re.compile(r"/api/projects/[^/]+/local-checks/register"), "/api/projects/<id>/local-checks/register"),
        (re.compile(r"/api/projects/[^/]+/local-checks/[^/]+/(?:latest|runs|dry-run|run-once|enable|disable|pause|resume|delete)"), "/api/projects/<id>/local-checks/<id>/action"),
        (re.compile(r"/api/projects/[^/]+/league/views"), "/api/projects/<id>/league/views"),
        (re.compile(r"/api/projects/[^/]+/league/views/(?:validate|register)"), "/api/projects/<id>/league/views/action"),
        (re.compile(r"/api/projects/[^/]+/league/views/[^/]+(?:/remove)?"), "/api/projects/<id>/league/views/<id>"),
        (re.compile(r"/api/projects/[^/]+/nodes/[^/]+"), "/api/projects/<id>/nodes/<id>"),
        (re.compile(r"/api/projects/[^/]+/nodes/pickup"), "/api/projects/<id>/nodes/pickup"),
        (re.compile(r"/api/projects/[^/]+/nodes/standardize"), "/api/projects/<id>/nodes/standardize"),
        (re.compile(r"/api/projects/[^/]+/nodes/fold"), "/api/projects/<id>/nodes/fold"),
        (re.compile(r"/api/projects/[^/]+/team"), "/api/projects/<id>/team"),
        (re.compile(r"/api/work"), "/api/work"),
        (re.compile(r"/api/work/[^/]+"), "/api/work/<id>"),
        (re.compile(r"/api/notifications"), "/api/notifications"),
        (re.compile(r"/api/notifications/ack-all"), "/api/notifications/ack-all"),
        (re.compile(r"/api/notifications/[^/]+/ack"), "/api/notifications/<id>/ack"),
        (re.compile(r"/api/decisions"), "/api/decisions"),
        (re.compile(r"/api/decisions/[^/]+"), "/api/decisions/<id>"),
        (re.compile(r"/api/decisions/[^/]+/answer"), "/api/decisions/<id>/answer"),
        (re.compile(r"/api/decisions/[^/]+/cancel"), "/api/decisions/<id>/cancel"),
        (re.compile(r"/api/inbox/clear-notices"), "/api/inbox/clear-notices"),
        (re.compile(r"/api/inbox/[^/]+/done"), "/api/inbox/<id>/done"),
        (re.compile(r"/api/inbox/[^/]+/adopt"), "/api/inbox/<id>/adopt"),
        (re.compile(r"/api/jobs"), "/api/jobs"),
        (re.compile(r"/api/jobs/adopt"), "/api/jobs/adopt"),
        (re.compile(r"/api/jobs/[^/]+/stop"), "/api/jobs/<id>/stop"),
        (re.compile(r"/api/chains"), "/api/chains"),
        (re.compile(r"/api/chains/tick"), "/api/chains/tick"),
        (re.compile(r"/api/chains/pools/[^/]+"), "/api/chains/pools/<id>"),
        (re.compile(r"/api/chains/[^/]+/pause"), "/api/chains/<id>/pause"),
        (re.compile(r"/api/chains/[^/]+/resume"), "/api/chains/<id>/resume"),
        (re.compile(r"/api/chains/[^/]+/cancel"), "/api/chains/<id>/cancel"),
        (re.compile(r"/api/chains/[^/]+/retry"), "/api/chains/<id>/retry"),
        (re.compile(r"/api/ledger/[^/]+/propose"), "/api/ledger/<id>/propose"),
        (re.compile(r"/api/branches"), "/api/branches"),
        (re.compile(r"/api/notes"), "/api/notes"),
        (re.compile(r"/api/fieldnotes"), "/api/fieldnotes"),
        (re.compile(r"/api/reply"), "/api/reply"),
        (re.compile(r"/api/focus"), "/api/focus"),
        (re.compile(r"/api/broadcast"), "/api/broadcast"),
        (re.compile(r"/api/dispatch"), "/api/dispatch"),
        (re.compile(r"/api/spawn"), "/api/spawn"),
        (re.compile(r"/api/summon"), "/api/summon"),
        (re.compile(r"/api/helpers"), "/api/helpers"),
        (re.compile(r"/api/attest"), "/api/attest"),
        (re.compile(r"/api/airlock"), "/api/airlock"),
        (re.compile(r"/api/airlock/escalate"), "/api/airlock/escalate"),
        (re.compile(r"/api/airlock/breaks"), "/api/airlock/breaks"),
        (re.compile(r"/api/airlock/breaks/[^/]+"), "/api/airlock/breaks/<id>"),
        (re.compile(r"/api/airlock/breaks/[^/]+/resolve"), "/api/airlock/breaks/<id>/resolve"),
        (re.compile(r"/api/oofda"), "/api/oofda"),
        (re.compile(r"/api/oofda/trigger"), "/api/oofda/trigger"),
        (re.compile(r"/api/oofda/policy"), "/api/oofda/policy"),
        (re.compile(r"/api/oofda/[^/]+"), "/api/oofda/<id>"),
        (re.compile(r"/api/oofda/[^/]+/advance"), "/api/oofda/<id>/advance"),
        (re.compile(r"/api/oofda/[^/]+/override"), "/api/oofda/<id>/override"),
        (re.compile(r"/api/oodpfa"), "/api/oodpfa"),
        (re.compile(r"/api/oodpfa/trigger"), "/api/oodpfa/trigger"),
        (re.compile(r"/api/oodpfa/policy"), "/api/oodpfa/policy"),
        (re.compile(r"/api/oodpfa/[^/]+"), "/api/oodpfa/<id>"),
        (re.compile(r"/api/oodpfa/[^/]+/advance"), "/api/oodpfa/<id>/advance"),
        (re.compile(r"/api/oodpfa/[^/]+/override"), "/api/oodpfa/<id>/override"),
        (re.compile(r"/api/subagent-lock"), "/api/subagent-lock"),
        (re.compile(r"/api/subagent-lock/classify"), "/api/subagent-lock/classify"),
        (re.compile(r"/api/provider-ban"), "/api/provider-ban"),
        (re.compile(r"/api/settings"), "/api/settings"),
        (re.compile(r"/api/restart"), "/api/restart"),
        (re.compile(r"/api/queue/lull"), "/api/queue/lull"),
        (re.compile(r"/api/fleet/halt"), "/api/fleet/halt"),
        (re.compile(r"/api/fleet/resume"), "/api/fleet/resume"),
        (re.compile(r"/api/fleet/guards"), "/api/fleet/guards"),
        (re.compile(r"/api/fleet/probe"), "/api/fleet/probe"),
        (re.compile(r"/api/fleet/hosts"), "/api/fleet/hosts"),
        (re.compile(r"/api/quota/plan"), "/api/quota/plan"),
        (re.compile(r"/api/quota/lease"), "/api/quota/lease"),
        (re.compile(r"/api/quota/release"), "/api/quota/release"),
        (re.compile(r"/api/quota/report-429"), "/api/quota/report-429"),
        (re.compile(r"/api/sweeps"), "/api/sweeps"),
        (re.compile(r"/api/sweeps/[^/]+/cancel"), "/api/sweeps/<id>/cancel"),
        (re.compile(r"/api/collapse/wake"), "/api/collapse/wake"),
        (re.compile(r"/api/seal/arm"), "/api/seal/arm"),
        (re.compile(r"/api/seal/break"), "/api/seal/break"),
        (re.compile(r"/api/seal/disarm"), "/api/seal/disarm"),
        (re.compile(r"/api/seal/release"), "/api/seal/release"),
        (re.compile(r"/api/seal/witness"), "/api/seal/witness"),
        (re.compile(r"/api/sessions/resume"), "/api/sessions/resume"),
        (re.compile(r"/api/retention/run"), "/api/retention/run"),
        (re.compile(r"/api/autopilot"), "/api/autopilot"),
        (re.compile(r"/api/autopilot/run"), "/api/autopilot/run"),
        (re.compile(r"/api/credits/config"), "/api/credits/config"),
        (re.compile(r"/api/vast/toggle"), "/api/vast/toggle"),
        (re.compile(r"/api/vast/config"), "/api/vast/config"),
        (re.compile(r"/api/vast/destroy"), "/api/vast/destroy"),
        (re.compile(r"/api/vast/tick"), "/api/vast/tick"),
        (re.compile(r"/api/phone/pair"), "/api/phone/pair"),
        (re.compile(r"/api/phone/unpair"), "/api/phone/unpair"),
        (re.compile(r"/api/orphans/prompt"), "/api/orphans/prompt"),
    )
    _INTERNAL_AUDIT_ENDPOINTS = frozenset({
        "send", "note", "notify", "ask", "reply", "work", "fieldnotes", "omni", "uploads",
        "media_upload", "media_transcribe", "media_save", "focus", "notifications", "jobs",
        "chain", "helpers", "quota", "create_agent", "agent_action", "message_cancel",
        "message_retry", "queue", "project", "agent", "collar", "choose", "broadcast",
        "attest", "dispatch", "spawn", "summon", "sweeps", "collapse", "decisions",
        "inbox", "ledger", "branches", "settings", "phone", "fleet", "retention", "sessions",
        "vast", "autopilot", "credits", "seal", "context", "decision", "omni_prompt", "oofda", "oodpfa", "subagent_lock",
        "lock:interrupt", "lock:switch_account", "lock:use_credits", "lock:relaunch",
        "lock:clear", "lock:compact", "lock:stop", "lock:choose", "lock:terminal_input",
        "lock:omni_prompt", "lock:delete",
    })
    _CANONICAL_AUDIT_TEMPLATES = frozenset(tpl for _rx, tpl in _AUDIT_ROUTE_PATTERNS) | frozenset({"/api/<other>", "/<other>"})
    _ALLOWED_AUDIT_ENDPOINTS = (
        _INTERNAL_AUDIT_ENDPOINTS
        | frozenset(f"GET:{t}" for t in _CANONICAL_AUDIT_TEMPLATES)
        | frozenset(f"POST:{t}" for t in _CANONICAL_AUDIT_TEMPLATES)
        | frozenset(f"PUT:{t}" for t in _CANONICAL_AUDIT_TEMPLATES)
        | frozenset(f"PATCH:{t}" for t in _CANONICAL_AUDIT_TEMPLATES)
        | frozenset(f"DELETE:{t}" for t in _CANONICAL_AUDIT_TEMPLATES)
    )

    @classmethod
    def _audit_endpoint(cls, path):
        """Map URL path to an exact fixed canonical route template (never echoing caller words, F04-AUDIT-REDACTION)."""
        clean = "/" + "/".join(seg for seg in str(path or "").split("/") if seg)
        for rx, tpl in cls._AUDIT_ROUTE_PATTERNS:
            if rx.fullmatch(clean):
                return tpl
        return "/api/<other>" if clean.startswith("/api/") else "/<other>"

    def agent_view(self, a, leads=None, marks=None, use=None, viewer=None, viewer_verified=False):
        qr = self.s.one("SELECT COUNT(*) n, MIN(created_at) since, (SELECT error FROM messages WHERE to_agent=? AND "
                        "state='queued' ORDER BY created_at LIMIT 1) why FROM messages WHERE to_agent=? AND "
                        "state='queued'", (a["id"], a["id"]))
        q, why = qr["n"], qr["why"] or ""
        st = self.t.status(a)
        if a["mode"] == "omni" or a["provider"] == ingine.PROVIDER:
            ost = self.omni.status_of(a["id"])
            st = {"running": True, "pid": None, "started_at": a.get("created_at"),
                  "state": "busy" if ost["state"] == "working" else "idle"}
        elif a["mode"] == "managed":  # a headless turn from before v2 is still finishing
            st["state"] = a["state"]
        block = None if (st["running"] or a["mode"] == "omni") else self.t.launch_block(a)
        term = self.t.term(a["id"]) if st["running"] else None
        asking = term.dialog() if term and a["provider"] != "shell" else None
        col = collar.public_view(self, a["id"])
        blind = self.is_blind(a["id"]) or col["mode"] != "OPEN" or col["logic_only_lock"]
        redacted = collar.is_redacted(self, a["id"], viewer, verified=viewer_verified)
        sealed_or_locked = (col["mode"] in collar.SEALED_MODES) or bool(col["logic_only_lock"])
        if redacted and sealed_or_locked:
            # D07: sealed/locked panels suppress terminal-derived dialog, choices, and composer/queue diagnostics
            asking = None
            dialog_choices = None
            queue_reason = None
        else:
            dialog_choices = term.choices() if (asking and term) else None
            qr_text = why[len("waiting: "):] if why.startswith("waiting: ") else why or None
            if redacted:
                qr_text = self._redact_queue_reason(qr_text)
            queue_reason = qr_text
        ex = self.agent_exhausted(a, use=use)
        if redacted and ex:
            # F07: suppress terminal/transcript-derived exhaustion reason on redacted panels.
            ex = exhausted.redact(ex)
        leads = leads if leads is not None else {a["project"]: self.lead_of(a["project"])}
        marks = marks if marks is not None else {a["project"]: nodes.marks(self, a["project"], lead=leads.get(a["project"]))}
        is_lead = leads.get(a["project"]) == a["id"]
        proj_out = self.s.outside(a["project"])
        h_obj = getattr(self, "handoff", None)
        cred_use = use if use is not None else (h_obj.cached_usage() if h_obj else None)
        cred_eff, cred_why = handoff.extra_usage_effective(self.s, a, use=cred_use)
        return {"id": a["id"], "project": a["project"], "title": a["title"], "provider": a["provider"],
                "account": a["account"], "model": a["model"], "is_fable": is_fable(a["model"]),
                "session_id": a["session_id"], "cwd": a["cwd"], "mode": a["mode"],
                "lead": is_lead, "can_write_outside": bool(proj_out["write"] and is_lead),
                "role": a.get("role"), "ghost": bool(a.get("ghost")),
                "blind": blind,
                "collar": col,
                "marks": (marks.get(a["project"]) or {}).get(a["id"]) or {},  # lead/architect/illustrator: on or auto
                "state": st["state"], "running": st["running"],
                "pid": st["pid"], "started_at": st["started_at"], "last_activity": a["last_activity"],
                "last_text": "" if redacted else (a["last_text"] or ""), "launch_block": block, "queued": q, "paused": bool(a.get("paused")),
                "exhausted": ex, "use_credits": bool(a.get("use_credits")),
                "use_credits_effective": cred_eff, "use_credits_reason": cred_why,
                "attest": claims.required(self.s, a),
                "queued_since": qr["since"], "asking": asking, "dialog_choices": dialog_choices,
                "queue_reason": queue_reason,
                "switching": self.t.switching.get(a["id"]),
                "context_tokens": a.get("context_tokens"), "context_window": a.get("context_window"),
                "recap": None if redacted else memory.recap(self.s, a)}  # the conversation that ended before this one, until dismissed

    def blind_agents(self):
        return set(self.s.setting("blind_agents", []) or [])

    def is_blind(self, aid):
        if aid in self.blind_agents():
            return True
        col = collar.get_collar(self, aid)
        return col["mode"] != "OPEN" or col["logic_only_lock"]

    def set_blind(self, aid, on, viewer=None):
        return collar.set_blind(self, aid, on, viewer=viewer)

    def tab_order(self, pid):
        return self.s.setting(f"tab_order:{pid}", []) or []

    def set_tab_order(self, pid, ids):
        """The order the owner dragged the project's tabs into; agents it does not name follow in the old order."""
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            raise ValueError("tab_order is a list of agent ids")
        self.s.set_setting(f"tab_order:{pid}", [x for x in dict.fromkeys(ids) if self.s.agent(x)][:200])

    def ordered(self, pid, agents):
        order = {aid: i for i, aid in enumerate(self.tab_order(pid))}
        return sorted(agents, key=lambda a: (order.get(a["id"], len(order)), 0))

    def project_view(self, p, agents, lead=..., seat_info=None, open_dec=None, queue_info=None):
        agents = self.ordered(p["id"], agents)
        srcs = self.source_cache.get(p["id"], [])
        times = [epoch(x["mtime"]) for x in srcs if x.get("mtime") and x.get("kind") != "cmd"]
        times += [epoch(a["last_activity"]) for a in agents if a["last_activity"]]
        last = max(times) if times else 0
        if open_dec is None:
            open_dec = len(self.s.decisions(p["id"], open_only=True))
        st = seat_info if seat_info is not None else nodes.seats(self, p["id"])
        q_counts = queue_info if queue_info is not None else queues.summary_by_project(self.s).get(p["id"], {})
        return {"id": p["id"], "name": p["name"], "goal": p["goal"], "next_step": p["next_step"],
                "paused": bool(p.get("paused")), "pinned": bool(p.get("pinned")), "reads": p.get("reads") or [],
                "outside_read": bool(p.get("outside_read")), "outside_write": bool(p.get("outside_write")),
                "status_note": p["status_note"], "archived": p["archived"], "updated_at": p["updated_at"],
                "last_activity": iso_from_epoch(last) if last else None,
                "stale": bool(last) and time.time() - last > STALE_S and not p["archived"],
                "agent_ids": [a["id"] for a in agents], "open_decisions": open_dec,
                "queue": q_counts,
                "lead": self.lead_of(p["id"]) if lead is ... else lead,
                "nodes": st["seats"], "node_extras": [x["agent"] for x in st["extras"] if not x["illustrator"]],
                "cwd": self.project_dir(p),
                "sources": p.get("sources") or []}

    def overview(self, viewer=None, *, viewer_verified=False):
        raw = self.s.agents()
        projs = self.s.projects()
        stored_all = self.s.setting(nodes.SETTING, {}) or {}
        def_prov = nodes.default_provider(self)
        now_t = time.time()
        by_proj = {}
        for a in raw:
            by_proj.setdefault(a["project"], []).append(a)
        seats_map = {p["id"]: nodes.seats(self, p["id"], now=now_t, agents=by_proj.get(p["id"], ()),
                                          stored_all=stored_all, proj=p, def_prov=def_prov) for p in projs}
        leads = {p["id"]: self.lead_of(p["id"], proj=p, agents=by_proj.get(p["id"], ()),
                                       seat_info=seats_map[p["id"]], stored_all=stored_all) for p in projs}
        marks = {p["id"]: nodes.marks(self, p["id"], st=seats_map[p["id"]], lead=leads[p["id"]],
                                      proj=p, stored_all=stored_all) for p in projs}
        use = accounts.usage()
        usd_per_1k = self.s.setting("agy_credit_usd_per_1k")
        if usd_per_1k is not None:
            for u in use.values():
                if u.get("credits"):
                    u["credits"] = credits.apply_price(u["credits"], usd_per_1k)
        self.handoff.set_usage(use)
        agents = [self.agent_view(a, leads, marks, use=use, viewer=viewer, viewer_verified=viewer_verified) for a in raw]
        inbox.expire_blocking(self)
        open_decs = [
            self._redact_decision_for(d, viewer, viewer_verified=viewer_verified)
            for d in self.s.decisions(open_only=True)
        ]
        dec_counts = {}
        for d in open_decs:
            dec_counts[d.get("project")] = dec_counts.get(d.get("project"), 0) + 1
        ag_by_proj = {}
        for a in agents:
            ag_by_proj.setdefault(a["project"], []).append(a)
        q_by_proj = queues.summary_by_project(self.s)
        projects = [self.project_view(p, ag_by_proj.get(p["id"], ()), lead=leads[p["id"]],
                                      seat_info=seats_map[p["id"]], open_dec=dec_counts.get(p["id"], 0),
                                      queue_info=q_by_proj.get(p["id"], {})) for p in projs]
        if any(a["project"] == "unsorted" for a in agents) and not self.s.project("unsorted"):
            projects.append({"id": "unsorted", "name": "Unsorted sessions", "goal": "Sessions not matched to a project",
                             "next_step": "", "status_note": "", "archived": False, "paused": False, "pinned": False,
                             "updated_at": None, "last_activity": None, "stale": False, "open_decisions": 0,
                             "sources": [], "lead": None,
                             "agent_ids": [a["id"] for a in agents if a["project"] == "unsorted"]})
        accts = [{**{k: x[k] for k in ("name", "kind", "label", "model", "auth")},
                  "agents": [a["id"] for a in agents if a["account"] == x["name"]],
                  **use.get(x["name"], {})} for x in discovery.accounts()]
        disk = code_fingerprint()
        imm = bool(os.environ.get("SB_IMMUTABLE_RELEASE"))
        code = {"running": CODE_AT_START, "disk": disk, "stale": (False if imm else (disk != CODE_AT_START)),
                "immutable_release": imm, "started_at": iso_from_epoch(STARTED_AT)}
        work = fleet.work_list(self, status="all", viewer=viewer, viewer_verified=viewer_verified)["items"]
        last_fn = fieldnotes.last_capture(self.s)
        if last_fn and last_fn.get("agent") and collar.is_redacted(self, last_fn["agent"], viewer, verified=viewer_verified):
            last_fn = None
        return {"ts": now(), "code": code, "router": None, "setup_needed": not config.configured(), "focus": self.focus, "last_fieldnote": last_fn, "projects": projects, "agents": agents, "accounts": accts,
                "fleet": hosts.summary(self), "vast": self.vast.status(), "inbox": inbox.badge(self), "decisions": open_decs,
                "work": [w for w in work if w["open"]] + [w for w in work if not w["open"]][:30]}

    def pending_messages(self, aid, viewer=None, *, viewer_verified=True):
        if not self.s.agent(aid):
            raise LookupError(aid)
        return {"agent": self.agent_view(self.s.agent(aid), viewer=viewer, viewer_verified=viewer_verified),
                "messages": [self._redact_msg_for(m, viewer, viewer_verified=viewer_verified) for m in self.s.q(
                    "SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at, id", (aid,))]}

    _COLLAR_AUDIT_EVENT_KINDS = frozenset({
        "collar_updated", "collar_egress_blocked", "collar_lock_released", "collar_break_glass",
    })

    def agent_events(self, aid, after=0, limit=200, viewer=None, *, viewer_verified=False):
        """Return agent event stream with non-audit event text redacted for collared/blinded panels."""
        rows = self.s.events(aid, after, limit)
        if not collar.is_redacted(self, aid, viewer, verified=viewer_verified):
            return rows
        out = []
        for ev in rows:
            if ev.get("kind") in self._COLLAR_AUDIT_EVENT_KINDS:
                if ev.get("kind") == "collar_egress_blocked":
                    try:
                        meta = json.loads(ev.get("text") or "{}")
                        if isinstance(meta, dict) and "endpoint" in meta:
                            ep = str(meta.get("endpoint") or "")
                            if ep not in self._ALLOWED_AUDIT_ENDPOINTS:
                                meta["endpoint"] = "<redacted>"
                                ev = {**ev, "text": json.dumps(meta, sort_keys=True, separators=(",", ":"))}
                    except ValueError:
                        ev = {**ev, "text": collar.REDACTED_MARKER, "redacted": True}
                out.append(ev)
            else:
                out.append({**ev, "text": collar.REDACTED_MARKER, "redacted": True})
        return out

    def cancel_message(self, mid, *, viewer=None, viewer_verified=False):
        with collar._COLLAR_LOCK:
            if viewer and viewer not in ("owner", "system"):
                collar.check_egress(self, viewer, "message_cancel")
            with self.s.tx():
                m = self.s.message(mid)
                if not m:
                    raise LookupError(mid)
                if m["state"] != "queued":
                    raise ValueError("This message has already left the queue; it cannot be canceled here.")
                self.s.x("UPDATE messages SET state='interrupted', error='canceled by the owner', finished_at=? WHERE id=?",
                         (now(), mid))
            updated = self.s.message(mid)
        return self._redact_msg_for(updated, viewer, viewer_verified=viewer_verified)

    def msg_view(self, m):
        read_at = m.get("read_at")
        al_meta = airlock.parse_meta(m.get("airlock_meta"))
        view = {"id": m["id"], "to": m["to_agent"], "from": m["from_agent"], "body": m["body"], "state": m["state"],
                "attempts": m["attempts"], "created_at": m["created_at"], "delivered_at": m["delivered_at"],
                "read_at": read_at, "finished_at": m["finished_at"], "reply": m["reply"], "error": m["error"],
                "hop": m["hop"], "mode": m.get("mode") or "queue", "sterile": bool(m.get("sterile")),
                "airlock": al_meta,
                "attachments": [{"id": u, "url": f"/api/uploads/{u}", "media_type": upload_path(u)[1]}
                                for u in json.loads(m.get("attachments") or "[]")]}
        if m["state"] == "delivered" and read_at:
            view["status_note"] = f"read at {read_at[11:16]}, reply when its turn ends"
        return view

    def _redact_msg_for(self, m, viewer, *, viewer_verified=True):
        view = self.msg_view(m)
        to_red = collar.is_redacted(self, m["to_agent"], viewer, verified=viewer_verified)
        frm_red = (m["from_agent"] not in (None, "owner", "system")
                   and collar.is_redacted(self, m["from_agent"], viewer, verified=viewer_verified)
                   and not (viewer_verified and m["to_agent"] == viewer)
                   and not collar.is_sterile_egress_text(m.get("body") or ""))
        brief_red = False
        if m.get("brief_meta"):
            bmeta, bvalid = nodes.parse_brief_meta(m)
            if not bvalid:
                brief_red = True
            elif bmeta and (
                collar.generation(self) != bmeta.get("source_gen")
                or any(collar.is_redacted(self, cid, viewer, verified=viewer_verified)
                       for cid in (bmeta.get("contributors") or ()))
            ):
                brief_red = True
        elif nodes.looks_like_legacy_brief(m) and (collar.generation(self) > 0 or collar.has_any_active(self)):
            brief_red = True
        if to_red or frm_red or brief_red:
            view["body"] = collar.REDACTED_MARKER
            if view.get("reply"):
                view["reply"] = collar.REDACTED_MARKER
            if view.get("error"):
                view["error"] = collar.REDACTED_MARKER
            view["attachments"] = []
            if view.get("airlock") is not None:
                view["airlock"] = airlock.redact_meta(view["airlock"])
            view["redacted"] = True
        return view

    def _redact_decision_for(self, d, viewer=None, *, viewer_verified=False):
        """Redact decision question/options/answer/choice/token/reason whenever its author panel is blinded/collared (V6-S2-04)."""
        row = dict(d)
        aid = row.get("agent")
        if aid and collar.is_redacted(self, aid, viewer, verified=viewer_verified):
            if "question" in row:
                row["question"] = collar.REDACTED_MARKER
            if "options" in row:
                row["options"] = []
            if row.get("answer"):
                row["answer"] = collar.REDACTED_MARKER
            if row.get("choice"):
                row["choice"] = collar.REDACTED_MARKER
            if row.get("token"):
                row["token"] = collar.REDACTED_MARKER
            if row.get("reason"):
                row["reason"] = collar.REDACTED_MARKER
            row["redacted"] = True
        return row

    def project_detail(self, pid, viewer=None, *, viewer_verified=True):
        if pid == "unsorted" and not self.s.project("unsorted"):
            p = {"id": "unsorted", "name": "Unsorted sessions", "goal": "Sessions not matched to a project",
                 "next_step": "", "status_note": "", "archived": False, "updated_at": None, "sources": []}
        else:
            p = self.s.project(pid)
        if not p:
            return None
        agents = [self.agent_view(a, viewer=viewer, viewer_verified=viewer_verified) for a in self.s.agents() if a["project"] == pid]
        ids = [a["id"] for a in agents]
        msgs = []
        for aid in ids:
            msgs += self.s.messages(agent=aid, limit=50)
        msgs = sorted({m["id"]: m for m in msgs}.values(), key=lambda m: m["created_at"], reverse=True)[:50]
        return {"project": self.project_view(p, agents), "agents": agents,
                "sources": self.source_cache.get(pid, []), "messages": [self._redact_msg_for(m, viewer, viewer_verified=viewer_verified) for m in msgs[:20]],
                "decisions": [self._redact_decision_for(d, viewer, viewer_verified=viewer_verified) for d in self.s.decisions(pid)]}

    # ---------- actions ----------
    def send(self, body, *, viewer=..., viewer_verified=True, expected_gen=None, media_ids=None):
        raw_body = body.get("body")
        to, text = body.get("to"), (raw_body or "").strip()
        orig_text = text
        idem = body.get("idem") or body.get("client_msg_id")
        attachments = [a for a in (body.get("attachments") or []) if isinstance(a, str)]
        for uid in attachments:
            if not upload_path(uid)[0]:
                raise ValueError(f"unknown upload {uid}")
        if not to or not (text or attachments):
            raise ValueError("to and a body or an attachment are required")
        agent = self.s.agent(to)
        frm = body.get("from")
        is_owner = frm in (None, "owner")
        airlock.reject_agent_bypass_keys(body, is_owner=is_owner)
        sender_id = None if frm in (None, "owner", "system") else frm
        sender = self.s.agent(sender_id) if sender_id else None
        # Enforce deterministic information-control collar BEFORE claims.on_send, cross-project wrappers, or lead-wake.
        pre_target = to
        if (not agent or agent["gone"]) and self.s.project(to):
            pre_target = self.lead_of(to) or to
        collar_check = collar.check_send(
            self, sender_id, pre_target,
            raw_body if raw_body is not None else text,
            attachments, is_owner=is_owner,
        )
        sterile_egress = bool(collar_check["sterile_egress"])
        if sender and agent and agent.get("ghost") and (sender.get("ghost") or not barrier.unlimited(sender["project"])):
            # to every agent a ghost does not exist (but to the owner's own project, which manages it for the owner)
            raise LookupError(f"no agent or project called {to}")
        if sender and (not agent or agent["gone"]) and not self.s.project(to) and self.s.agent_outside(sender)["write"]:
            live = sorted({a["project"] for a in self.s.agents() if _talkable(a)})
            raise LookupError(f"no agent or project called {to}. Projects you can write to (their lead answers): "
                              + ", ".join(live))
        if sender and agent and not agent["gone"] and agent["project"] != sender["project"] \
                and not barrier.unlimited(sender["project"]) and self.s.project(agent["project"]):
            # from outside a project you talk to its lead, who manages the rest; answering an
            # agent that wrote to you first is the exception
            lead = self.lead_of(agent["project"])
            wrote_first = self.s.one("SELECT 1 x FROM messages WHERE from_agent=? AND to_agent=? AND state!='held' LIMIT 1",
                                     (agent["id"], sender["id"]))
            if lead and lead != agent["id"] and not wrote_first:
                to, agent = lead, self.s.agent(lead)
            if agent["id"] == lead and not wrote_first and text and not sterile_egress:
                text = (f"[Switchboard: from {sender['id']} on project {sender['project']}, written to project "
                        f"{agent['project']}. You hold its Lead seat: answer it yourself or pass it to the agent of "
                        f"your project who knows (`sb context` lists them), and reply with `sb send {sender['id']} "
                        f"\"...\"`.]\n{text}")
        if agent and agent["gone"] and to in collapse.archived(self.s):
            self.check_cross_project(body.get("from"), agent)
            collapse.wake_project_lead(self, agent["project"], agent_id=to)
            agent = self.s.agent(to)
        if (not agent or agent["gone"]) and self.s.project(to):
            lead = self.lead_of(to)
            if not lead and (any(v.get("project") == to for v in collapse.archived(self.s).values())
                             or collapse.config(self.s).get("enabled")):
                self.check_cross_project(body.get("from"), {"id": to, "project": to})
                woken = collapse.wake_project_lead(self, to)
                lead = woken["agent"]["id"]
            if not lead:
                raise ValueError(f"project {to} has no agent that can take a message")
            to, agent = lead, self.s.agent(lead)
            if sender and sender["project"] != agent["project"] and text and not sterile_egress:
                text = (f"[Switchboard: from {sender['id']} on project {sender['project']}, written to project "
                        f"{agent['project']}. You hold its Lead seat: answer it yourself or pass it to the agent of "
                        f"your project who knows (`sb context` lists them), and reply with `sb send {sender['id']} "
                        f"\"...\"`.]\n{text}")
        if not agent or agent["gone"]:
            raise LookupError(f"unknown agent {to}")
        if agent["provider"] == "shell":
            raise ValueError(f"{to} is a plain shell; messages go to agents")
        provider_ban.check_provider(agent["provider"], self, model=agent.get("model"), action=f"send to {agent['id']}")
        # D11: always re-run full collar.check_send on the resolved sender/recipient after any redirect or wake
        # (including same-ID wakes), and re-verify atomically under _COLLAR_LOCK at enqueue time.
        collar_check = collar.check_send(
            self, sender_id, agent["id"],
            raw_body if raw_body is not None else orig_text,
            attachments, is_owner=is_owner,
        )
        sterile_egress = bool(collar_check["sterile_egress"])
        if sterile_egress:
            text = orig_text
        if sender and text and not sterile_egress:  # "are you sure?": the jobs and files a claim names are looked at (switchboard/claims.py)
            text = claims.on_send(self, sender, text)
        if text and body.get("from") != "system" and not text.startswith("/") and not sterile_egress and claims.required(self.s, agent):
            text += "\n" + claims.FOOTER  # the attest box: every request it gets says a receipt is expected
        self.check_cross_project(body.get("from"), agent)
        ex_warn = None
        use = self.handoff.cached_usage()
        ex = self.agent_exhausted(agent, use=use)
        if ex:
            ex_shown = (
                exhausted.redact(ex)
                if collar.is_redacted(self, agent["id"], sender_id, verified=(not is_owner))
                else ex
            )
            if body.get("from") not in (None, "owner", "system"):
                peers = []
                if sender and (sender["project"] == agent["project"] or barrier.unlimited(sender["project"])):
                    for p_ag in self.project_agents(agent["project"]):
                        if p_ag["id"] in (agent["id"], sender["id"]) or p_ag.get("paused"):
                            continue
                        if not self.agent_exhausted(p_ag, use=use):
                            peers.append(p_ag["id"])
                raise ValueError(exhausted.format_refusal(agent, ex_shown, peers=peers))
            if not exhausted.is_recovery_slash(text):
                label = "out of context" if ex_shown["kind"] == "out_of_context" else "out of tokens"
                ex_warn = f"{agent['id']} is {label}: {ex_shown['reason']}"
        hop = int(body.get("hop") or 0)
        if hop > 6:
            raise PermissionError(f"hop limit: this message is {hop} agent hops from the owner; stop and report")
        mode = body.get("mode") if body.get("mode") in ("queue", "inject", "interrupt") else \
            (agent.get("default_mode") or "queue")
        if agent["mode"] == "terminal":
            mode = "queue"  # typed into the terminal once its composer is empty
        # Compute deterministic OOFDA/OODPFA triggers OUTSIDE _COLLAR_LOCK (never on sterile/collared/ghost).
        oofda_block = ""
        oodpfa_block = ""
        if (is_owner and text and not sterile_egress and not orig_text.startswith("/")
                and not agent.get("ghost") and agent.get("project")
                and oofda.matches_oofda_trigger(orig_text)
                and not collar.is_redacted(self, agent["id"], None, verified=False)):
            try:
                ores = oofda.trigger(
                    self.s, agent["project"], agent=agent["id"], triggered_by="owner",
                    source="owner_send", text=orig_text, prompt_hash=oofda.prompt_digest(orig_text),
                )
                oofda_block = ores.get("injection_text") or ""
            except Exception:
                oofda_block = ""
        if (is_owner and text and not sterile_egress and not orig_text.startswith("/")
                and not agent.get("ghost") and agent.get("project")
                and oodpfa.matches_oodpfa_trigger(orig_text)
                and not collar.is_redacted(self, agent["id"], None, verified=False)):
            try:
                odres = oodpfa.trigger(
                    self.s, agent["project"], agent=agent["id"], triggered_by="owner",
                    source="owner_send", text=orig_text, prompt_hash=oodpfa.prompt_digest(orig_text),
                )
                oodpfa_block = odres.get("injection_text") or ""
            except Exception:
                oodpfa_block = ""
        with collar._COLLAR_LOCK:
            if expected_gen is not None and collar.generation(self) != expected_gen:
                raise PermissionError("collar generation changed before message enqueue")
            live_agent_pre = self.s.agent(to)
            if not live_agent_pre or live_agent_pre.get("gone"):
                raise LookupError(f"no agent called {to}")
            final_check = collar.check_send(
                self, sender_id, live_agent_pre["id"],
                raw_body if raw_body is not None else orig_text,
                attachments, is_owner=is_owner,
            )
            sterile_egress = bool(final_check["sterile_egress"])
            if sterile_egress:
                text = orig_text
                if mode in ("inject", "interrupt"):
                    mode = "queue"  # F09b/F10a: sterile triggers run in a dedicated queued turn, never inject/interrupt
            # V6-S2-03 + V9-S2-02 + V10-S2-01: atomically re-fetch live target/sender rows, re-verify collar
            # generation, upload authorization, and media authorization (for BOTH recipient AND sender including
            # owner) inside ONE SQLite tx BEFORE enqueuing any first-use seat brief or message row.
            with self.s.tx():
                if expected_gen is not None and collar.generation(self) != expected_gen:
                    raise PermissionError("collar generation changed before message enqueue")
                live_agent = self.s.agent(to)
                if not live_agent or live_agent.get("gone"):
                    raise LookupError(f"no agent called {to}")
                live_sender = self.s.agent(sender_id) if sender_id else None
                if sender_id and (not live_sender or live_sender.get("gone")):
                    raise PermissionError(f"unknown or removed sender {sender_id}")
                if not is_owner and live_sender and live_agent:
                    self.check_cross_project(body.get("from"), live_agent)
                snd_viewer = None if is_owner else sender_id
                snd_verified = False if is_owner else (True if viewer is ... else bool(viewer_verified))
                snd_me = None if is_owner else (
                    live_sender if (live_sender and not barrier.unlimited(live_sender["project"])) else None
                )
                if attachments:
                    for uid in attachments:
                        uerr = self.upload_access_error(
                            uid, viewer=snd_viewer, viewer_verified=snd_verified, me=snd_me,
                        )
                        if uerr:
                            raise PermissionError(uerr)
                if media_ids:
                    if sterile_egress:
                        raise PermissionError("media references are forbidden on sterile turns")
                    rcpt_me = live_agent if (live_agent and not barrier.unlimited(live_agent["project"])) else None
                    for med_id in media_ids:
                        mm, mstatus = ingine.media_meta_checked(med_id)
                        if mstatus != "ok" or not mm:
                            raise PermissionError("attached media metadata unreadable or invalid")
                        merr = self._media_access_error(mm, viewer=live_agent["id"], viewer_verified=True, me=rcpt_me)
                        if merr:
                            raise PermissionError(merr)
                        serr = self._media_access_error(
                            mm, viewer=snd_viewer, viewer_verified=snd_verified, me=snd_me,
                        )
                        if serr:
                            raise PermissionError(serr)
                nodes.brief_if_new(self, live_agent)  # a seat that never ran is briefed ONLY after all checks pass
                enqueue_text = text
                if (not sterile_egress and not live_agent.get("ghost")
                        and not collar.is_redacted(self, live_agent["id"], None, verified=False)):
                    if oofda_block:
                        enqueue_text = f"{enqueue_text}\n\n{oofda_block}"
                    if oodpfa_block:
                        enqueue_text = f"{enqueue_text}\n\n{oodpfa_block}"
                m, dup = self.s.enqueue(to, enqueue_text, frm=body.get("from") or "owner", idem=idem,
                                        hop=hop, wait_reply=bool(body.get("wait")), attachments=attachments,
                                        mode=mode, sterile=sterile_egress)
                agent = live_agent
        if not dup and (body.get("from") or "owner") == "owner" and agent.get("project") and not agent.get("ghost"):
            if shared.detect_note_kind(orig_text) == "ethnographic":
                shared.record_ethnographic_note(self.s, agent["project"], orig_text, frm="owner")
            if fieldnotes.matches_ethnographic_prefix(orig_text):
                try:
                    fieldnotes.maybe_append_from_owner(self, agent["project"], orig_text, require_prefix=True, agent_id=agent["id"])
                except Exception:
                    pass
        if not dup and m["state"] == "queued":
            if mode == "inject" and not self.r.inject(m):
                self.s.x("UPDATE messages SET mode='queue' WHERE id=? AND state='queued'", (m["id"],))
            elif mode == "interrupt":
                # V5-S2-06: commit interrupt state under _COLLAR_LOCK, then release lock BEFORE pipe/kill/tmux I/O.
                io_handles = None
                with collar._COLLAR_LOCK:
                    cur_m = self.s.message(m["id"])
                    if cur_m and cur_m["state"] == "queued":
                        try:
                            collar.check_send(
                                self, sender_id, to,
                                raw_body if raw_body is not None else orig_text,
                                attachments, is_owner=is_owner,
                            )
                            collar.check_lock_action(self, to, "interrupt")
                            io_handles = self.r.interrupt_locked(to, note="stopped by the owner to send a new message")
                        except PermissionError:
                            self.s.x("UPDATE messages SET mode='queue' WHERE id=? AND state='queued'", (m["id"],))
                if io_handles is not None:
                    self.r._interrupt_io(io_handles)
            m = self.s.message(m["id"])
        resp_viewer = sender_id if viewer is ... else viewer
        resp_verified = True if viewer is ... else bool(viewer_verified)
        msg_out = self._redact_msg_for(m, resp_viewer, viewer_verified=resp_verified) if dup else self.msg_view(m)
        out = {"message": msg_out, "duplicate": dup}
        if ex_warn:
            out["warning"] = ex_warn
        return out

    def default_accounts(self):
        d = dict(self.s.setting("default_account", {}) or {})
        kinds = {}
        for x in discovery.accounts():
            kinds.setdefault(x["kind"], []).append(x["name"])
        for prov, names in kinds.items():
            if provider_ban.is_banned(prov, self):
                d.pop(prov, None)
                continue
            if d.get(prov) not in names:
                d[prov] = names[0]
        for prov in list(d):
            if provider_ban.is_banned(prov, self):
                d.pop(prov, None)
        return d

    def switch_account(self, aid, account, confirm=False):
        a = self.s.agent(aid)
        if not a:
            raise LookupError(aid)
        collar.check_lock_action(self, aid, "switch_account")
        kinds = {x["name"]: x["kind"] for x in discovery.accounts()}
        if kinds.get(account) != a["provider"]:
            raise ValueError(f"{account} is not a {a['provider']} account")
        self.gather_drop(aid)  # a switch by hand outranks a waiting "move agents to this account"
        if a["mode"] == "terminal":
            self.t.switch_account(aid, account, confirm)
        elif a["mode"] == "managed":
            self.s.set_agent(aid, account=account, account_pending=None)
            self.s.event(aid, "system", f"account switched to {account} (next turn)")
        else:
            self.s.set_agent(aid, account_pending=None if account == a["account"] else account)
            self.s.event(aid, "system", f"account {account} applies when this tab moves to the switchboard")
        return self.agent_view(self.s.agent(aid))

    def set_use_credits(self, aid, on, relaunch=True, confirm=False):
        """Owner toggle: arm or disarm Antigravity extra G1 AI credits (useG1Credits).
        Effective activation is strictly gated on 0% base tokens remaining across all non-parked accounts;
        only relaunches a running terminal when its effective useG1Credits flag actually changes."""
        a = self.s.agent(aid)
        if not a or a.get("gone"):
            raise LookupError(aid)
        collar.check_lock_action(self, aid, "use_credits")
        if a["provider"] != "antigravity":
            raise ValueError(f"{aid} is a {a['provider']} agent; extra usage credits apply only to Antigravity agents")
        want = bool(on)
        self.s.set_agent(aid, use_credits=1 if want else 0)
        self.s.event(aid, "system", f"extra usage credits {'enabled' if want else 'disabled'} by owner")
        updated = self.s.agent(aid)
        use = self.handoff.cached_usage() or self.handoff.usage()
        eff, why = handoff.extra_usage_effective(self.s, updated, use=use)
        relaunched = False
        busy_deferred = False
        if relaunch and a["mode"] == "terminal" and self.t.running(aid):
            cur_eff = handoff.running_use_credits(self.t.term(aid))
            if cur_eff is None or cur_eff != eff:
                if confirm or not self.t.busy(aid):
                    self.t.relaunch(aid, {}, confirm=bool(confirm))
                    relaunched = True
                else:
                    busy_deferred = True
        return {"agent": self.agent_view(self.s.agent(aid), use=use), "use_credits": want,
                "use_credits_effective": eff, "use_credits_reason": why,
                "relaunched": relaunched, "busy_deferred": busy_deferred}

    def gather(self, account):
        """Owner: every agent of this account's type moves to it, and it becomes the default for new ones. A stopped
        agent is set at once; a running one relaunches the same conversation when it is idle (gather_tick, one per
        tick), so nothing is cut off in the middle of a turn. Returns what happened to each."""
        kind = next((x["kind"] for x in discovery.accounts() if x["name"] == account), None)
        if kind not in discovery.AGENT_CLIS:
            raise LookupError(f"account {account}")
        self.s.set_setting("default_account", {**self.default_accounts(), kind: account})
        wait = dict(self.s.setting("gathering", {}) or {})
        out = {"account": account, "moved": [], "waiting": []}
        for a in self.s.agents():
            if collar.is_locked(self, a["id"]):
                wait.pop(a["id"], None)
                continue
            if a["provider"] != kind or a["account"] == account:
                wait.pop(a["id"], None)
            elif a["mode"] == "terminal" and self.t.running(a["id"]):
                wait[a["id"]] = account
                out["waiting"].append(a["id"])
            else:
                wait.pop(a["id"], None)
                self.switch_account(a["id"], account)
                out["moved"].append(a["id"])
        self.s.set_setting("gathering", wait)
        return out

    def gather_drop(self, aid):
        wait = self.s.setting("gathering", {}) or {}
        if aid in wait:
            wait.pop(aid)
            self.s.set_setting("gathering", wait)

    def gather_tick(self):
        """Move one waiting agent that is idle now; the rest wait for the next tick (relaunches are not stacked)."""
        wait = self.s.setting("gathering", {}) or {}
        for aid, account in list(wait.items()):
            a = self.s.agent(aid)
            if not a or a["account"] == account or a["mode"] != "terminal" or collar.is_locked(self, aid):
                self.gather_drop(aid)
                continue
            if aid in self.t.switching or (self.t.running(aid) and (self.t.busy(aid) or self.t.status(a)["state"] != "idle")):
                continue
            self.gather_drop(aid)
            self.s.event(aid, "system", f"moving to {account} with the other agents (owner)")
            was_running = self.t.running(aid)
            t = self.t.term(aid) if was_running else None
            had_bg = bool(t and t.background()) or bool(
                self.s.one("SELECT 1 n FROM jobs WHERE agent=? AND state IN ('running','queued')", (aid,)))
            self.t.switch_account(aid, account)
            if was_running and had_bg:  # only nudge agents that actually had background work or active jobs
                self.s.enqueue(aid, GATHER_NUDGE.format(account=account), frm="owner", idem=f"gather:{aid}:{int(time.time())}")
            return

    def quota_tick(self):
        """Page the owner when an account runs out of tokens or an agent is stuck out of context (at most once per
        reset window / session), so silent stalls surface immediately."""
        from . import antigravity
        now_s = time.time()
        for x in discovery.accounts():
            if x["kind"] != "antigravity":
                continue
            hit = antigravity.quota_hit(x.get("config_dir"), now=now_s)
            if hit and hit["resets"] > now_s and now_s - hit["at"] < 1800:
                subs, sub_at = antigravity.subscription_usage(x.get("config_dir"), now=now_s)
                own = [l for l in (subs or []) if "gemini" in l["group"].lower()]
                if own and sub_at and sub_at > hit["at"] and all(l["left"] > 0 for l in own):
                    continue  # live /usage after the 429 already shows quota recovered
                cred = credits.reading(x["name"], x.get("config_dir"), now_s=now_s)
                if cred and (cred.get("remaining") or 0) > 0 and (cred.get("read_at_epoch") or 0) > hit["at"]:
                    continue  # extra usage credits are active after the 429
                ags = [a["id"] for a in self.s.agents() if a["account"] == x["name"] and a["provider"] == "antigravity"]
                self.notify(None, f"{x['name']}: quota ran out at {time.strftime('%H:%M', time.localtime(hit['at']))}, "
                            f"resets {time.strftime('%a %H:%M', time.localtime(hit['resets']))} ({len(ags)} agents on it)",
                            kind="quota", idem=f"agy-quota:{x['name']}:{int(hit['at']) // 1800}", project="switchboard",
                            source=x["name"])
        use = self.handoff.usage()
        by_acct = {}
        for a in self.s.agents():
            if a.get("gone") or a["provider"] not in exhausted.PROVIDERS or not self.t.running(a["id"]):
                continue
            # F07-NOTIFICATION-REDACTION: linearize exhaustion selection + collar redaction + notification write under _COLLAR_LOCK.
            with collar._COLLAR_LOCK:
                ex = self.agent_exhausted(a, use=use)
                if not ex:
                    continue
                if ex["kind"] == "out_of_tokens" and ex["source"] == "account_quota":
                    key = (a["account"], ex.get("resets") or "")
                    by_acct.setdefault(key, (ex, []))[1].append(a["id"])
                elif ex["kind"] == "out_of_context" and not autoclear.holding(self.s, a["id"]):
                    ex_reason = (
                        collar.REDACTED_MARKER
                        if collar.is_redacted(self, a["id"], None, verified=False)
                        else ex["reason"]
                    )
                    self.notify(a["id"], f"is out of context ({ex_reason}); agent pings are blocked until cleared/compacted",
                                kind="context", idem=f"ctx-exhausted:{a['id']}:{a.get('session_id') or 'none'}")
        for (acct_name, resets), (ex, aids) in by_acct.items():
            self.notify(None, f"{acct_name}: out of tokens ({ex['reason']}; {len(aids)} running agent"
                        f"{'' if len(aids) == 1 else 's'} blocked from pings: {', '.join(aids[:5])})",
                        kind="quota", idem=f"acct-exhausted:{acct_name}:{resets or int(now_s) // 3600}",
                        project="switchboard", source=acct_name)

    def create_agent(self, b):
        airlock.reject_agent_bypass_keys(b, is_owner=(b.get("from") in (None, "owner")))
        collar.check_egress(
            self, b.get("from"), "create_agent",
            byte_len=len(str(b.get("prompt") or b.get("title") or "").encode("utf-8")),
        )
        provider = b.get("provider")
        if not provider and b.get("account"):
            provider = next((a["kind"] for a in discovery.accounts() if a["name"] == b["account"]), None)
        if provider not in (*PROVIDERS, ingine.PROVIDER):
            raise ValueError("provider must be one of " + ", ".join((*PROVIDERS, ingine.PROVIDER)))
        provider_ban.check_provider(provider, self, model=b.get("model"), action="create_agent")
        if b.get("ghost") and provider not in ghost.PROVIDERS:
            raise ValueError("a ghost agent is a Claude, Codex or Antigravity agent")
        acct = None if provider == "shell" else (
            b.get("account") or (ingine.PROVIDER if provider == ingine.PROVIDER else self.default_accounts().get(provider))
        )
        if provider not in ("shell", ingine.PROVIDER) and acct not in {a["name"] for a in discovery.accounts() if a["kind"] == provider}:
            raise ValueError(f"no {provider} account named {acct}; add one on the Setup page" if acct else
                             f"no {provider} account yet; add one on the Setup page")
        pid = b.get("project")
        if b.get("cwd"):
            cwd = os.path.expanduser(b["cwd"])
        else:  # no folder given: the project's own folder, else the workspace root
            cwd = (self.ensure_project_dir(pid) if pid and pid != "unsorted" else None) or config.workspace()
            os.makedirs(cwd, exist_ok=True)
        if not os.path.isdir(cwd):
            raise ValueError(f"cwd {cwd} does not exist")
        self.check_cross_project(b.get("from"), {"id": pid or self.project_for(cwd), "project": pid or self.project_for(cwd)})
        title = b.get("title") or ("shell" if provider == "shell" else "agent")
        base = discovery.slug(b.get("id") or title)
        if base == "desk":
            raise PermissionError("desk has been removed; projects are isolated")
        aid, n = base, 2
        while self.s.agent(aid):
            aid, n = f"{base}-{n}", n + 1
        sid = (b.get("session_id") or "").strip() or None
        if sid and not re.fullmatch(r"[\w.-]{8,96}", sid):
            raise ValueError("session id should look like 12345678-abcd-… (Hermes: local-…)")
        if sid and self.s.one("SELECT id FROM agents WHERE session_id=? AND gone=0", (sid,)):
            raise ValueError(f"session {sid} already belongs to agent "
                             f"{self.s.one('SELECT id FROM agents WHERE session_id=? AND gone=0', (sid,))['id']}")
        is_omni = provider == ingine.PROVIDER
        a = self.s.add_agent({"id": aid, "project": pid or self.project_for(cwd), "title": title,
                              "provider": provider, "account": acct, "model": b.get("model") or None,
                              "mode": "omni" if is_omni else "terminal",
                              "session_id": None if provider == "shell" else (
                                  sid or (new_id("ing") if is_omni else (str(uuid.uuid4()) if provider in ("claude", "api") else None))),
                              "cwd": cwd, "permission_mode": b.get("permission_mode") or None,
                              "effort": b.get("effort") or None, "state": "idle", "project_pinned": 1,
                              "ghost": 1 if b.get("ghost") else 0,
                              "last_activity": now()})
        if b.get("prompt"):
            self.s.enqueue(
                aid, b["prompt"], frm=b.get("from") or "owner", idem=b.get("idem"),
                brief_meta=b.get("brief_meta"),
            )
        return self.agent_view(a)

    def adopt(self, aid):
        a = self.s.agent(aid)
        if not a:
            raise LookupError(aid)
        if a["mode"] == "managed":
            return self.agent_view(a)
        if a["provider"] == "claude":
            live = [x for x in discovery.claude_live_sessions() if x.get("sessionId") == a["session_id"]
                    and x.get("pid") and discovery.pid_alive(x["pid"])]
            if live:
                raise PermissionError("the session is still open in a terminal; exit it there (/exit), then adopt")
        elif a["pane"]:
            raise PermissionError("close the Codex TUI in its pane first, then adopt")
        if not a["session_id"]:
            raise ValueError("no session id known for this agent")
        self.s.set_agent(aid, mode="managed", pane=None, state="idle", gone=0, project_pinned=1)
        self.s.x("UPDATE messages SET state='queued', error=NULL WHERE to_agent=? AND state='held'", (aid,))
        self.s.event(aid, "system", "adopted: switchboard now delivers turns headlessly")
        return self.agent_view(self.s.agent(aid))

    def restart(self):
        """Re-exec the hub on the code now on disk, once that code imports cleanly. Terminals (pty holders) and
        headless turns are separate processes and carry on; pages reconnect by themselves."""
        chk = subprocess.run([sys.executable, "-c", "import switchboard.hub"], cwd=ROOT, capture_output=True,
                             text=True, timeout=60)
        if chk.returncode:
            err = (chk.stderr or chk.stdout).strip().splitlines()
            raise PermissionError("not restarting: the code on disk does not load: " + " | ".join(err[-3:]))

        def reexec():
            self.stop_flag.set()
            os.chdir(ROOT)
            os.execv(sys.executable, [sys.executable, "-m", "switchboard.hub"])

        threading.Timer(0.5, reexec).start()
        return {"ok": True, "running": CODE_AT_START, "disk": code_fingerprint()}

    # ---------- notifications (the page's inbox) ----------
    def notify(self, agent, text, kind="notify", level="need", idem=None, project=None, source=None, paths=()):
        """Something for the owner. level 'need' = they have to act; 'info' = FYI (expires after an hour).
        A notice no agent filed (a timer, a script) still gets a project: the one named, else the one the owner
        adopted its source into, else the one whose folder holds its unit file or working directory."""
        text = (text or "").strip()
        if not text:
            raise ValueError("text is required")
        with collar._COLLAR_LOCK:
            if kind == "notify" and agent and agent not in ("owner", "system"):
                collar.check_egress(self, agent, "notify", byte_len=len(text.encode("utf-8")))
            a = self.s.agent(agent) if agent else None
            if project and project != "unsorted" and not self.s.project(project):  # only a project the caller named
                raise ValueError(f"no project {project}")
            project = project or (a or {}).get("project")
            if not a:
                source = notice_source(source, text)
            if not project or project == "unsorted":
                project = self.adopted_project(source, paths)
            level = "need" if level == "need" else "info"
            with self.s.tx():
                if idem:
                    existing = self.s.one("SELECT * FROM notifications WHERE idem=?", (idem,))
                    if existing:
                        return existing
                # CLI invocations have fresh idempotency keys. Repeating the same open
                # notification must not multiply the owner's requests. Decisions retain
                # their own identity so each question can still be answered separately.
                if kind == "notify" and level == "need":
                    existing = self.s.one("SELECT * FROM notifications WHERE agent IS ? AND project IS ? "
                                          "AND kind=? AND level=? AND text=? AND acked_at IS NULL "
                                          "ORDER BY created_at DESC LIMIT 1", (agent, project, kind, level, text))
                    if existing:
                        return existing
                nid = new_id("n")
                self.s.x("INSERT OR IGNORE INTO notifications(id,idem,agent,project,kind,level,text,created_at,source) VALUES(?,?,?,?,?,?,?,?,?)",
                         (nid, idem or nid, agent, project, kind, level, text, now(), None if a else source))
                return self.s.one("SELECT * FROM notifications WHERE idem=?", (idem or nid,))

    def adopted_project(self, source, paths=()):
        """The project a notice with no agent behind it belongs to, or None: the owner's standing choice for its
        source, else the project whose folder holds one of the paths (its unit file, its working directory)."""
        if source:
            rule = self.s.one("SELECT project FROM adoptions WHERE source=?", (source,))
            if rule and self.s.project(rule["project"]):
                return rule["project"]
        for path in paths or ():
            pid = self.project_for(os.path.realpath(os.path.expanduser(str(path)))) if path else "unsorted"
            if pid != "unsorted":
                return pid
        return None

    def adopt(self, iid, project):
        """The owner files an inbox item that has no project under one. Its source is remembered: every other open
        item from that source moves too, and whatever it files later lands in that project."""
        if not project or project == "unsorted" or not self.s.project(project):
            raise ValueError(f"no project {project}")
        if self.s.decision(iid):
            self.s.x("UPDATE decisions SET project=? WHERE id=?", (project, iid))
            self.s.x("UPDATE notifications SET project=? WHERE idem=?", (project, f"decision:{iid}"))
            return {"id": iid, "project": project, "source": None, "moved": 1}
        n = self.s.one("SELECT * FROM notifications WHERE id=?", (iid,))
        if not n:
            raise LookupError(iid)
        a = self.s.agent(n["agent"]) if n["agent"] else None
        source = None if a else notice_source(n["source"], n["text"])
        moved = 1
        with self.s.tx():
            self.s.x("UPDATE notifications SET project=?, source=COALESCE(source, ?) WHERE id=?", (project, source, iid))
            if source:
                self.s.x("INSERT INTO adoptions(source,project,created_at) VALUES(?,?,?) "
                         "ON CONFLICT(source) DO UPDATE SET project=excluded.project", (source, project, now()))
                for r in self.s.q("SELECT id, agent, source, text FROM notifications WHERE acked_at IS NULL AND id!=? "
                                  "AND (project IS NULL OR project='unsorted')", (iid,)):
                    if not (r["agent"] and self.s.agent(r["agent"])) and notice_source(r["source"], r["text"]) == source:
                        self.s.x("UPDATE notifications SET project=?, source=? WHERE id=?", (project, source, r["id"]))
                        moved += 1
        return {"id": iid, "project": project, "source": source, "moved": moved}

    def notifications(self, *, viewer=None, viewer_verified=False):
        with collar._COLLAR_LOCK:
            self.s.x("UPDATE notifications SET acked_at=? WHERE acked_at IS NULL AND level='info' AND created_at<?",
                     (now(), iso_from_epoch(time.time() - 3600)))
            rows = self.s.q("SELECT * FROM notifications WHERE acked_at IS NULL ORDER BY (level='need') DESC, created_at")
            out = []
            for r in rows:
                item = dict(r)
                if item.get("agent") and collar.is_redacted(self, item["agent"], viewer, verified=viewer_verified):
                    item["text"] = collar.REDACTED_MARKER
                    item["redacted"] = True
                out.append(item)
            return {"items": out, "need": sum(1 for r in out if r["level"] == "need")}

    def ack(self, nid=None, where=None, args=(), *, actor="owner"):
        with collar._COLLAR_LOCK:
            collar.check_egress(self, actor, "notifications", byte_len=0)
            if nid:
                self.s.x("UPDATE notifications SET acked_at=? WHERE id=? AND acked_at IS NULL", (now(), nid))
            else:
                self.s.x(f"UPDATE notifications SET acked_at=? WHERE acked_at IS NULL AND {where or '1=1'}", (now(), *args))

    def waiting_changed(self, aid, waiting, why=""):
        """A terminal is stuck on a question only the owner can answer (permission or trust prompt), or no longer."""
        if waiting:
            if not self.s.one("SELECT 1 n FROM notifications WHERE agent=? AND kind='waiting' AND acked_at IS NULL", (aid,)):
                self.notify(aid, f"is waiting for you in its terminal: {why}", kind="waiting")
        else:
            self.ack(where="agent=? AND kind='waiting'", args=(aid,))

    def set_focus(self, agent=None, inbox=False):
        if inbox:
            self.focus = {"inbox": True, "ts": now()}
            self.s.set_setting("owner_focus", self.focus)
            return self.focus
        a = self.s.agent(agent)
        if not a:
            raise LookupError(agent)
        self.focus = {"agent": a["id"], "project": a["project"], "ts": now()}
        self.s.set_setting("owner_focus", self.focus)
        return self.focus

    def dispatch(self, b):
        """Start an agent on a project with one task (`sb dispatch`, e.g. from a watchdog script or another agent).
        The same idem never starts a second agent."""
        airlock.reject_agent_bypass_keys(b, is_owner=(b.get("from") in (None, "owner")))
        pid, task = b.get("project"), (b.get("task") or "").strip()
        p = self.s.project(pid) if pid else None
        if not p or not task:
            raise ValueError("project (an existing project id) and task are required")
        collar.check_egress(self, b.get("from"), "dispatch", byte_len=len(task.encode("utf-8")))
        self.check_cross_project(b.get("from"), {"id": pid, "project": pid})
        hold = inbox.dispatch_paused(self.s, project=pid)
        if hold:
            raise ValueError(f"dispatch paused on project {pid} awaiting human attestation {hold['id']}")
        if b.get("idem"):
            frm = b.get("from") or "owner"
            m = self.s.one("SELECT to_agent FROM messages WHERE from_agent=? AND (client_idem=? OR idem=?)",
                           (frm, b["idem"], b["idem"]))
            if m and self.s.agent(m["to_agent"]) and self.s.agent(m["to_agent"]).get("project") == pid:
                return {"agent": self.agent_view(self.s.agent(m["to_agent"])), "duplicate": True}
        prov, model, acct = (b.get("provider") or "").strip() or None, b.get("model"), b.get("account")
        if not prov and model:
            low = model.lower()
            if any(k in low for k in ("gemini", "neon", "argon", "carbon", "hydrogen", "orchestrator")):
                prov = "antigravity"
            elif low.startswith(("gpt-", "o1", "o3", "o4")) or any(k in low for k in ("astra", "terra", "sol")):
                prov = "codex"
            elif "claude" in low or any(k in low for k in ("opus", "sonnet", "haiku", "fable")):
                prov = "claude"
        if prov or model:
            provider_ban.check_provider(prov, self, model=model, action="sb dispatch")
        if not acct and not prov:
            ra = self.router_account()
            if ra and not provider_ban.is_banned(ra["kind"], self):
                acct = ra["name"]
                prov = ra["kind"]
        if not prov and not model and not acct:
            want, wmodel = nodes.seat_default(self, "lead")
            placed = nodes.place(self, "lead", want, wmodel)
            if placed[2]:
                prov, model, acct = nodes.PROVIDERS[placed[0]]["cli"], placed[1], placed[2]
        if prov:
            provider_ban.check_provider(prov, self, model=model, action="sb dispatch")
        verified_ctx = memory.verified_state(pid, max_tokens=700, query=task)
        prompt = f"{verified_ctx}\n\n{task}" if verified_ctx else task
        create_b = {"project": pid, "cwd": b.get("cwd"), "title": b.get("title") or f"task-{pid}",
                    "model": model, "account": acct,
                    "permission_mode": "auto", "prompt": prompt, "idem": b.get("idem"),
                    "from": b.get("from") or "owner"}
        if prov:
            create_b["provider"] = prov
        a = self.create_agent(create_b)
        self.s.event(a["id"], "system", f"dispatched by {b.get('from') or 'owner'}")
        self.notify(a["id"], f"agent dispatched on {pid} by {b.get('from') or 'owner'}: {task[:160]}",
                    kind="dispatch", level="info", idem=f"dispatch:{b.get('idem') or a['id']}")
        return {"agent": a, "duplicate": False}

    # ---------- setup (your accounts) ----------
    def setup_view(self):
        cfg = config.load()
        ra = self.router_account()
        return {"configured": bool(cfg["accounts"]), "workspace": cfg.get("workspace") or config.DEFAULT_WORKSPACE,
                "accounts": [config.public(a) for a in cfg["accounts"]], "presets": config.PRESETS,
                "router_account": ra["name"] if ra else None, "detect": config.detect()}

    def save_setup(self, b):
        items = b.get("accounts")
        if not isinstance(items, list):
            raise ValueError("accounts must be a list")
        for a in items:  # "use the key in $OPENAI_API_KEY" from the setup page
            if not a.get("api_key") and a.get("key_env"):
                a["api_key"] = config.env_key(a["key_env"])
        config.set_accounts(items, b.get("workspace"))
        if b.get("router_account"):
            self.s.set_setting("router_account", b["router_account"])
        os.makedirs(config.workspace(), exist_ok=True)
        self.ensure_router()
        return self.setup_view()

    def wake_decisions(self):
        with self._decision_cond:
            self._decision_gen += 1
            self._decision_cond.notify_all()

    def answer(self, did, answer, by="owner"):
        is_orphan = False
        with collar._COLLAR_LOCK:
            collar.check_egress(self, by, "decision", byte_len=len(str(answer or "").encode("utf-8")))
            with self.s.tx():
                d = self.s.decision(did)
                if not d:
                    raise LookupError(did)
                if d["state"] != "open":
                    return d
                if d["agent"] and self.s.agent(d["agent"]):
                    collar.check_inbound(
                        self, None if by in (None, "owner") else by, d["agent"],
                        is_owner=(by in (None, "owner")), text=answer or "",
                    )
                is_orphan = bool(self.s.setting(f"orphan_dec:{did}"))
                self.s.x("UPDATE decisions SET state='answered', answer=?, answered_at=?, answered_by=? WHERE id=? AND state='open'",
                         (answer, now(), by, did))
                self.ack(where="idem=?", args=(f"decision:{did}",), actor="system")
                if not is_orphan and d["agent"] and self.s.agent(d["agent"]):
                    if d.get("blocking"):
                        self.s.event(d["agent"], "system", f"owner attested decision {did}: {answer[:140]}")
                    else:
                        self.s.enqueue(d["agent"], f"Owner answered your question {did} (\"{d['question']}\"): {answer}",
                                       frm="owner", idem=f"answer:{did}")
        self.wake_decisions()
        if is_orphan:
            orphans.handle_answer(self, did, answer)
        if by == "owner":
            airlock.resolve_by_decision(self, did, answer, by=by)
        return self.s.decision(did)


    def terminal_session(self, sock, a, start):
        """One browser terminal: replay bounded scrollback, coalesce & stream output, resync in-band, forward keys/resizes."""
        aid = a["id"]
        init_blocked = None
        with collar._COLLAR_LOCK:
            if collar.is_locked(self, aid):
                try:
                    collar.check_lock_action(self, aid, "terminal_input")
                except PermissionError as e:
                    init_blocked = str(e)
                else:
                    init_blocked = collar.LOCK_REFUSAL
            elif collar.is_redacted(self, aid, None, verified=False):
                init_blocked = "agent is blinded/collared; terminal stream redacted"
        if init_blocked is not None:
            try:
                sock.send(json.dumps({"t": "blocked", "reason": init_blocked}))
            except (OSError, ConnectionError):
                pass
            sock.close()
            return
        cond = threading.Condition()
        pending = bytearray()
        pending_chunks = 0
        want_resync = False
        want_reset = False
        vis_active = True       # client {t:"vis", active:false} pauses live WS frames while unfocused (zero redraws)
        dirty_paused = False    # PTY bytes arrived while unfocused -> one atomic catch-up frame on return to focus
        last_resync = 0.0
        last_send = 0.0
        exit_event = None  # (True, code) when CLI exits

        def _curtain_reason():
            return collar.curtain_reason_fast(self, aid)

        def _effective_bp(cur_term):
            if cur_term is not None:
                bp = getattr(cur_term, "bracketed_paste", None)
                if bp is not None:
                    return bp
                if getattr(cur_term, "alive", False) and getattr(cur_term, "provider", None) in terminals.BRACKETED_PASTE_CLIS:
                    return True
            return None

        def send_replay(buf_bytes, max_bytes=terminals.BROWSER_REPLAY_MAX, atomic=False, bracketed_paste=None):
            if not buf_bytes:
                if bracketed_paste is True:
                    with collar._COLLAR_LOCK:
                        if _curtain_reason():
                            return False
                    sock.send(terminals.BRACKETED_PASTE_ON)
                    return True
                return False
            # V5-S2-06: check collar + build replay payload under _COLLAR_LOCK, release lock BEFORE sock.send().
            with collar._COLLAR_LOCK:
                if _curtain_reason():
                    return False
                if atomic:
                    payload = terminals.atomic_replay(buf_bytes, max_bytes, bracketed_paste=bracketed_paste)
                else:
                    bp = bracketed_paste if bracketed_paste is not None else terminals.bracketed_paste_state(buf_bytes)
                    replay = terminals.clean_tail(buf_bytes, max_bytes)
                    if len(replay) > 4096:
                        payload = terminals.SYNC_BEGIN + terminals.strip_sync(replay) + terminals.SYNC_END
                    else:
                        payload = terminals.balance_sync(replay)
                    payload = terminals.inject_bracketed_paste(payload, bp)
            sock.send(payload)
            return True

        def status(**kw):
            st = self.t.status(self.s.agent(aid))
            return json.dumps({"t": "status", "state": st["state"], "running": st["running"], **kw})

        held = aid in self.t.held  # the owner stopped it: show the scrollback and a Start button, do not relaunch
        if start and not self.t.running(aid) and not held and aid not in self.t.switching:
            if a["mode"] == "managed":
                self.convert_managed()
                a = self.s.agent(aid)
            try:
                self.t.launch(a)
            except PermissionError as e:
                # D15: route launch-error scrollback through guarded send_replay serialized with _COLLAR_LOCK
                send_replay(self.t.scrollback(aid))
                sock.send(json.dumps({"t": "blocked", "reason": str(e)}))
                if _curtain_reason():
                    sock.close()
                    return
            except Exception as e:
                sock.send(json.dumps({"t": "blocked", "reason": f"launch failed: {e}"}))
                if _curtain_reason():
                    sock.close()
                    return
        t = self.t.term(aid)
        behind = threading.Event()

        def watchdog():  # a browser that stops reading is cut off: never a writer stuck in send forever
            while not sock.closed:
                behind.wait(1.0)
                if behind.is_set() or (sock.sending_since and time.time() - sock.sending_since > SEND_TIMEOUT_S):
                    sock.abort()
                    with cond:
                        cond.notify_all()

        threading.Thread(target=watchdog, daemon=True).start()

        def listener(kind, payload):
            nonlocal pending_chunks, want_resync, dirty_paused, exit_event
            if behind.is_set() or sock.closed:
                return
            with cond:
                if kind == "resync":
                    pending.clear()
                    pending_chunks = 0
                    if not vis_active:
                        dirty_paused = True
                        return
                    want_resync = True
                    cond.notify()
                    return
                if kind == "o":
                    if not vis_active:
                        dirty_paused = True
                        return
                    if not want_resync:
                        pending.extend(payload)
                        pending_chunks += 1
                        if sock.sending_since and (len(pending) > WS_MAX_BACKLOG or pending_chunks > 4096):
                            behind.set()
                            cond.notify()
                            return
                        if len(pending) > WS_MAX_BACKLOG:
                            pending.clear()
                            pending_chunks = 0
                            want_resync = True
                    cond.notify()
                    return
                exit_event = (True, payload)
                cond.notify()

        stream_filter = terminals.BrowserStreamFilter()
        RESYNC_COALESCE_S = 0.25
        WS_BURST_PACE_S = 0.033  # coalesce rapid TUI spinner bursts to <=30 Hz (0ms delay on first byte after idle)

        def writer():
            nonlocal pending_chunks, want_resync, want_reset, last_resync, last_send, exit_event, t
            wait_s = None
            while not sock.closed:
                if behind.is_set():
                    sock.abort()
                    return
                with cond:
                    now_m = time.monotonic()
                    resync_due = vis_active and want_resync and (now_m - last_resync >= RESYNC_COALESCE_S)
                    pace_rem = (WS_BURST_PACE_S - (now_m - last_send)) if (vis_active and pending and not want_resync and len(pending) < WS_CHUNK) else 0.0
                    data_ready = vis_active and bool(pending) and not want_resync and pace_rem <= 0.0
                    if not want_reset and not resync_due and not data_ready and exit_event is None and not behind.is_set() and not sock.closed:
                        if not vis_active:
                            timeout = 1.0
                        elif want_resync:
                            rem = max(0.01, RESYNC_COALESCE_S - (now_m - last_resync))
                            timeout = min(rem, wait_s) if wait_s is not None else rem
                        elif pace_rem > 0.0:
                            timeout = min(pace_rem, wait_s) if wait_s is not None else pace_rem
                        else:
                            timeout = wait_s if wait_s is not None else 1.0
                        cond.wait(timeout=timeout)
                    if behind.is_set() or sock.closed:
                        if behind.is_set():
                            sock.abort()
                        return
                    do_reset = want_reset
                    if do_reset:
                        want_reset = False
                    now_m = time.monotonic()
                    do_resync = vis_active and want_resync and (now_m - last_resync >= RESYNC_COALESCE_S)
                    if do_resync:
                        want_resync = False
                        pending.clear()
                        pending_chunks = 0
                        chunk = None
                        ex = None
                    elif vis_active and not want_resync and pending and (now_m - last_send >= WS_BURST_PACE_S or len(pending) >= WS_CHUNK):
                        n = min(len(pending), WS_CHUNK)
                        chunk = bytes(pending[:n])
                        del pending[:n]
                        if not pending:
                            pending_chunks = 0
                        ex = None
                    elif exit_event is not None:
                        ex = exit_event
                        exit_event = None
                        chunk = None
                    else:
                        chunk = None
                        ex = None
                try:
                    reason = _curtain_reason()
                    if reason:
                        try:
                            sock.send(json.dumps({"t": "blocked", "reason": reason}))
                        except (OSError, ConnectionError):
                            pass
                        sock.close()
                        return
                    if do_reset:
                        stream_filter.reset()
                        wait_s = None
                        cur_t = self.t.term(aid) or t
                        if _effective_bp(cur_t) is True:
                            sock.send(terminals.BRACKETED_PASTE_ON)
                    if do_resync:
                        with cond:
                            last_resync = time.monotonic()
                        stream_filter.reset()
                        wait_s = None
                        cur_t = self.t.term(aid) or t
                        if cur_t:
                            t = cur_t
                            with cur_t.lock:
                                snap = bytes(cur_t.buf)
                                bp = _effective_bp(cur_t)
                        else:
                            snap = b""
                            bp = None
                        sock.send(json.dumps({"t": "resync_atomic"}))
                        send_replay(snap, max_bytes=terminals.RESYNC_REPLAY_MAX, atomic=True, bracketed_paste=bp)
                        sock.send(status())
                        with cond:
                            last_send = time.monotonic()
                    elif chunk is not None:
                        frames, wait_s = stream_filter.feed(chunk, time.monotonic())
                        for fr in frames:
                            # V5-S2-06: check collar under _COLLAR_LOCK, release lock BEFORE writing to socket.
                            reason = _curtain_reason()
                            if reason:
                                sock.send(json.dumps({"t": "blocked", "reason": reason}))
                                sock.close()
                                return
                            sock.send(fr)
                        if frames:
                            with cond:
                                last_send = time.monotonic()
                    elif ex is not None:
                        for fr in stream_filter.flush():
                            reason = _curtain_reason()
                            if reason:
                                sock.send(json.dumps({"t": "blocked", "reason": reason}))
                                sock.close()
                                return
                            sock.send(fr)
                        wait_s = None
                        sock.send(json.dumps({"t": "exit", "code": ex[1]}))
                    elif wait_s is not None and vis_active:
                        frames, wait_s = stream_filter.poll(time.monotonic())
                        for fr in frames:
                            reason = _curtain_reason()
                            if reason:
                                sock.send(json.dumps({"t": "blocked", "reason": reason}))
                                sock.close()
                                return
                            sock.send(fr)
                        if frames:
                            with cond:
                                last_send = time.monotonic()
                except (OSError, ConnectionError):
                    return

        try:  # from the first replay on: whatever happens, the listener goes and the socket is closed
            if t:
                with t.lock:
                    replay = bytes(t.buf)
                    bp = _effective_bp(t)
                    t.listeners.add(listener)
                send_replay(replay, bracketed_paste=bp)
                sock.send(status())
            elif not start or held or aid in self.t.switching or self.t.launch_block(self.s.agent(aid)) is None:
                send_replay(self.t.scrollback(aid))
                sock.send(status(held=held))
            threading.Thread(target=writer, daemon=True).start()
            while True:
                op, data = sock.recv()
                if op != ws.TEXT:
                    continue
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                cur = self.t.term(aid)
                if not cur:
                    continue
                if t is not cur:  # the CLI was relaunched (account switch): follow the new one
                    if t:
                        t.listeners.discard(listener)
                    t = cur
                    with t.lock:
                        t.listeners.add(listener)
                try:
                    if msg.get("t") == "i" and isinstance(msg.get("d"), str):
                        if _curtain_reason():
                            with collar._COLLAR_LOCK:
                                collar.check_lock_action(self, aid, "terminal_input")
                                if collar.is_redacted(self, aid, None, verified=False):
                                    raise PermissionError("agent is blinded/collared; terminal input refused")
                        with cond:
                            vis_active = True
                            last_send = 0.0  # interactive keystrokes echo with 0ms pacing delay
                            if dirty_paused:
                                dirty_paused = False
                                want_resync = True
                                last_resync = 0.0
                            cond.notify()
                        cur.note_owner_input(msg["d"])
                        cur.write(msg["d"])
                    elif msg.get("t") == "vis":
                        active = bool(msg.get("active", True))
                        with cond:
                            was = vis_active
                            vis_active = active
                            if not active:
                                if pending:
                                    pending.clear()
                                    pending_chunks = 0
                                    dirty_paused = True
                            elif not was:
                                if dirty_paused:
                                    dirty_paused = False
                                    pending.clear()
                                    pending_chunks = 0
                                    want_resync = True
                                    last_resync = 0.0
                                cond.notify()
                    elif msg.get("t") == "r":
                        if not _curtain_reason():
                            cur.resize(msg.get("cols") or 120, msg.get("rows") or 40)
                    elif msg.get("t") == "redraw":
                        reason = _curtain_reason()
                        if reason:
                            raise PermissionError(reason)
                        with cond:
                            pending.clear()
                            pending_chunks = 0
                            want_resync = False
                            want_reset = True
                            cond.notify()
                        cur.redraw(msg.get("cols") or None, msg.get("rows") or None)
                except PermissionError as e:
                    try:
                        sock.send(json.dumps({"t": "blocked", "reason": str(e)}))
                    except (OSError, ConnectionError):
                        pass
                    sock.close()
                    break
                except (OSError, ConnectionError, ValueError):
                    pass
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            cur_t = self.t.term(aid)
            for term_obj in {t, cur_t}:
                if term_obj:
                    term_obj.listeners.discard(listener)
                    term_obj.last_viewed = time.time()
            sock.closed = True
            with cond:
                cond.notify_all()


# ---------------- HTTP ----------------
def make_handler(hub):
    class H(BaseHTTPRequestHandler):
        server_version = "switchboard/0"

        def log_message(self, *a):
            pass

        def _json(self, code, obj, etag=None, raw_bytes=None, extra_headers=()):
            data = raw_bytes if raw_bytes is not None else json.dumps(obj, default=str).encode()
            use_gzip = len(data) > 4096 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            if use_gzip:
                data = gzip.compress(data, compresslevel=1)
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                if etag:
                    self.send_header("ETag", etag)
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):  # the caller hung up (a timed-out CLI, a closed page)
                self.close_connection = True

        def _provided_owner_token(self):
            """Extract caller-supplied owner token from X-Switchboard-Owner-Token header or sb_owner cookie."""
            hdr = self.headers.get(barrier.OWNER_TOKEN_HEADER)
            if hdr:
                return hdr
            cookie_hdr = self.headers.get("Cookie") or ""
            for part in cookie_hdr.split(";"):
                if "=" in part:
                    ck, cv = part.split("=", 1)
                    if ck.strip() == barrier.OWNER_COOKIE and cv.strip():
                        return cv.strip()
            return None

        def _owner_token_valid(self):
            """Verify cryptographic per-state-dir owner token from header or HttpOnly sb_owner cookie (F03)."""
            expected = getattr(hub, "owner_token", None)
            if not expected:
                return False
            hdr = self.headers.get(barrier.OWNER_TOKEN_HEADER)
            if hdr and barrier.verify_owner_token(hdr, expected):
                return True
            cookie_hdr = self.headers.get("Cookie") or ""
            for part in cookie_hdr.split(";"):
                if "=" in part:
                    ck, cv = part.split("=", 1)
                    if ck.strip() == barrier.OWNER_COOKIE and barrier.verify_owner_token(cv.strip(), expected):
                        return True
            return False

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
            if self.viewer_verified and self.viewer:
                body["from"] = self.viewer
                if body.get("project"):
                    hub.context_scope(self.viewer, pid=body["project"])
                for key in ("agent", "beside"):
                    if body.get(key):
                        hub.context_scope(self.viewer, aid=body[key])
            elif not self.owner_at_keys:
                raise PermissionError("unauthenticated mutation refused; authenticate as a hub-recorded agent or owner")
            return body

        def _identify(self):
            """Derive caller identity and `self.actor` once per request from kernel peer inspection + owner token.

            - `self.viewer_verified` is True ONLY when `barrier.identify` matched an actual hub-recorded
              live agent process `(pid, start_time)` in the caller's ancestry (F02).
            - `self.owner_at_keys` is True ONLY when the caller presented a valid `owner.token` (header or
              `sb_owner` cookie), has kernel UID matching the hub UID, and has zero agent ancestry (F03).
            - `self.actor` is `self.viewer` if `self.viewer_verified`, `"owner"` if `self.owner_at_keys`,
              else `None` (fail closed on every mutation, F01).
            """
            claim = self.headers.get("X-Switchboard-Agent")
            claimed_agent = claim if claim and claim != "owner" else None
            self.viewer, self.owner_at_keys, self.viewer_verified, self.actor = None, False, False, None
            c = barrier.identify(
                self.client_address[1], self.server.server_port,
                hub_agent_pids=hub.live_agent_pids(),
                owner_token_valid=self._owner_token_valid(),
            )
            if c is None:
                c = barrier.NOBODY
            self._caller = c
            is_auth_route = (self.command == "POST" and urlparse(self.path).path == "/api/auth")
            if c.unmanaged:
                if self.command != "GET" and not is_auth_route:
                    raise PermissionError("this looks like an agent running outside Switchboard or detached from its "
                                          "session, so the hub will not take its word for who it is; call sb from the "
                                          "agent's own session")
                return
            if c.verified and c.agent:
                self.viewer = c.agent
                self.viewer_verified = True
                self.actor = c.agent
                return
            if c.agent:
                self.viewer = c.agent
                self.viewer_verified = False
                self.actor = None
                return
            if c.owner_surface:
                if claimed_agent and hub.s.agent(claimed_agent):
                    # Explicit claim of an existing agent id without recorded-agent ancestry never escalates to owner
                    # or verified agent identity.
                    self.viewer = claimed_agent
                    self.viewer_verified = False
                    self.owner_at_keys = False
                    self.actor = None
                    return
                self.owner_at_keys = True
                self.actor = "owner"
                return
            if claimed_agent:
                self.viewer = claimed_agent
            self.viewer_verified = False
            self.owner_at_keys = False
            self.actor = None

        def _scope(self, path, me):
            """The checks that need the thing named in the path: an agent acts only on its own project's."""
            viewer = me["id"]
            if barrier.unlimited(me["project"]):  # the owner's own project acts on any project's
                return
            read = self.command == "GET" and (
                path.endswith(("/context", "/memory", "/wiki", "/nodes", "/queue", "/queue/next"))
                or bool(re.search(r"/queue/\d+$", path))
            )  # what a read grant opens
            match = re.match(r"/api/agents/([\w.-]+)", path)
            if match:
                hub.context_scope(viewer, aid=match.group(1), read=read)
            match = re.match(r"/api/projects/([\w.-]+)", path)
            if match:
                hub.context_scope(viewer, pid=match.group(1), read=read)
            match = re.fullmatch(r"/api/work/(\d+)", path)
            if match:
                hub.context_scope(viewer, pid=fleet.work_item(hub, match.group(1))["project"] or "__unassigned__")
            match = re.match(r"/api/messages/([\w.-]+)", path)
            if match:
                msg = hub.s.message(match.group(1))
                if msg:
                    hub.context_scope(viewer, aid=msg["to_agent"])
            match = re.match(r"/api/jobs/([\w-]+)", path)
            if match and match.group(1) != "adopt":
                job = hub.s.one("SELECT project FROM jobs WHERE id=?", (match.group(1),))
                if job and job["project"] != me["project"]:
                    raise PermissionError(f"{match.group(1)} belongs to another project; agents act on their own project's jobs only")
            if re.fullmatch(r"/api/inbox/[\w.-]+/adopt", path):
                raise PermissionError("only the owner files an inbox item under a project")
            match = re.fullmatch(r"/api/inbox/([\w.-]+)/done", path)
            if match:
                if hub.s.decision(match.group(1)):
                    raise PermissionError("only the owner answers or closes a decision")
                need = hub.s.one("SELECT project FROM notifications WHERE id=?", (match.group(1),))
                if need and need["project"] != me["project"]:
                    raise PermissionError("that item belongs to another project")
            match = re.fullmatch(r"/api/decisions/([\w.-]+)(?:/(?:wait|cancel))?", path)
            if match:
                dec = hub.s.decision(match.group(1))
                if dec and dec.get("project") != me["project"]:
                    raise PermissionError("that decision belongs to another project")

        def _bytes(self, data, media):
            self.send_response(200)
            self.send_header("Content-Type", media or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return None

        def _media_file(self, path, media, *, fd=None, size=None, preloaded=None, start_gen=None):
            """Serve a local media file with HTTP Range support (video/audio seeking) strictly OUTSIDE `_COLLAR_LOCK` (V5-S2-06)."""
            try:
                if size is None:
                    size = os.fstat(fd).st_size if fd is not None else os.path.getsize(path)
                rng = self.headers.get("Range") or ""
                start, end = 0, size - 1
                status = 200
                m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
                if m and size > 0:
                    s_raw, e_raw = m.group(1), m.group(2)
                    if s_raw:
                        start = min(int(s_raw), size - 1)
                        end = min(int(e_raw), size - 1) if e_raw else size - 1
                    elif e_raw:
                        start = max(0, size - int(e_raw))
                        end = size - 1
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return None
                    status = 206
                length = max(0, end - start + 1) if size else 0
                self.send_response(status)
                self.send_header("Content-Type", media or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                if preloaded is not None:
                    self.wfile.write(preloaded[start:start + length])
                    return None
                if fd is not None:
                    f = os.fdopen(fd, "rb")
                    fd = None
                else:
                    f = open(path, "rb")
                with f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        if start_gen is not None and collar.generation(hub) != start_gen:
                            self.close_connection = True
                            break
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
                return None
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        def _omni_sse(self, scope, project=None, *, viewer=None, viewer_verified=False):
            """Stream live Omni SSE events (delta, emerging, item, status, error, done) to the browser.
            Enforces viewer-aware collar redaction per event under `_COLLAR_LOCK` before writing outside the lock (V6-S2-01)."""
            import queue as _q
            q = hub.omni.subscribe(scope, project=project)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                init = json.dumps(hub.omni.status_of(scope), separators=(",", ":"))
                self.wfile.write(f"event: status\ndata: {init}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        proj_data = hub.omni.project_event(
                            scope, msg["event"], msg["data"], viewer=viewer, viewer_verified=viewer_verified,
                        )
                        if proj_data is None:
                            continue
                        body = json.dumps(proj_data, ensure_ascii=False, separators=(",", ":"))
                        frame = f"event: {msg['event']}\ndata: {body}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                    except _q.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.omni.unsubscribe(scope, q)
            return None

        def _refuse(self, write=False):
            """Why this request must not be served (another site's page, a rebound DNS name), or None."""
            host = (self.headers.get("Host") or "").lower()
            if host not in ALLOWED_HOSTS:
                return f"host {host or '?'} is not allowed (SB_ALLOWED_HOSTS)"
            origin = (self.headers.get("Origin") or "").lower()
            if origin and urlparse(origin).netloc not in ALLOWED_HOSTS:
                return f"requests from {origin} are not allowed"
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if write and ctype in SIMPLE_TYPES:  # a cross-site form could send these without a CORS preflight
                return "send JSON (Content-Type: application/json)"
            return None

        def _guard(self, fn):
            why = self._refuse(write=self.command in ("POST", "PUT", "PATCH", "DELETE"))
            if why:
                self.close_connection = True
                return self._json(403, {"error": why})
            try:
                self._identify()
                path = urlparse(self.path).path
                if self.command == "POST" and path == "/api/auth":
                    res = fn()
                    if res is not None:
                        code, obj = res
                        self._json(code, obj)
                    return
                if self.command == "GET":
                    if self.viewer_verified and self.viewer:
                        me = hub.s.agent(self.viewer)
                        if not me or me["gone"]:
                            raise PermissionError("unknown or removed agent")
                        if me.get("ghost"):
                            if not ghost.may("GET", path, me):
                                raise PermissionError(ghost.REFUSAL)
                        elif not barrier.agent_may("GET", path, me["project"]):
                            raise PermissionError(barrier.refusal(path))
                        named = re.match(r"/api/agents/([\w.-]+)", path)
                        if named and named.group(1) != me["id"] and (hub.s.agent(named.group(1)) or {}).get("ghost") \
                                and (me.get("ghost") or not barrier.unlimited(me["project"])):
                            raise LookupError(named.group(1))
                        if not me.get("ghost"):
                            self._scope(path, me)
                    elif self.owner_at_keys:
                        pass
                    else:
                        if not barrier.anonymous_may("GET", path):
                            raise PermissionError(
                                "unverified read refused; authenticate as a hub-recorded agent or owner"
                            )
                        self.viewer = None
                        self.viewer_verified = False
                        self.actor = None
                else:
                    # F01: EVERY mutation requires verified live hub-recorded agent OR authenticated owner.
                    # Never grant mutation authority from an unverified agent claim or fall back to owner!
                    if self.actor is None or not (self.viewer_verified or self.owner_at_keys):
                        raise PermissionError(
                            "unauthenticated mutation refused; authenticate as a hub-recorded agent or owner"
                        )
                    if self.viewer_verified:
                        me = hub.s.agent(self.viewer)
                        if not me or me["gone"]:
                            raise PermissionError("unknown or removed agent")
                        if me.get("ghost"):
                            if not ghost.may(self.command, path, me):
                                raise PermissionError(ghost.REFUSAL)
                        elif not barrier.agent_may(self.command, path, me["project"]):
                            raise PermissionError(barrier.refusal(path))
                        named = re.match(r"/api/agents/([\w.-]+)", path)
                        if named and named.group(1) != me["id"] and (hub.s.agent(named.group(1)) or {}).get("ghost") \
                                and (me.get("ghost") or not barrier.unlimited(me["project"])):
                            raise LookupError(named.group(1))
                        if not me.get("ghost"):
                            self._scope(path, me)
                        # F04: defense-in-depth egress enforcement on every shared mutation (including maintainer routes),
                        # leaving fine-grained send/self-collar routes to their dedicated handlers.
                        is_send = (self.command == "POST" and path == "/api/messages")
                        is_self_patch = (self.command == "PATCH" and path == f"/api/agents/{self.viewer}")
                        if not is_send and not is_self_patch:
                            collar.check_egress(
                                hub, self.actor, f"{self.command}:{hub._audit_endpoint(path)}",
                                byte_len=int(self.headers.get("Content-Length") or 0),
                            )
                res = fn()
                if res is None:
                    return
                code, obj = res
                self._json(code, obj)
            except NeedsConfirm as e:
                self._json(409, {"error": str(e), "needs_confirm": True})
            except LookupError as e:
                self._json(404, {"error": f"not found: {e}"})
            except PermissionError as e:
                self._json(409, {"error": str(e)})
            except (ValueError, KeyError) as e:
                self._json(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                self._json(500, {"error": str(e)})

        def do_GET(self):
            u = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            path = u.path
            m = re.fullmatch(r"/ws/agents/([\w.-]+)", path)
            if m:
                why = self._refuse()
                if why:
                    return self._json(403, {"error": why})
                try:  # a terminal takes keystrokes: another agent's typed into it is an agent acting as the owner
                    self._identify()
                    if not self.owner_at_keys:
                        return self._json(403, {"error": "terminals are for the owner's dashboard"})
                except PermissionError as e:
                    return self._json(403, {"error": str(e)})
                aid = m.group(1)
                if collar.is_locked(hub, aid):
                    return self._json(409, {"error": collar.LOCK_REFUSAL})
                if collar.is_redacted(hub, aid, None, verified=False):
                    return self._json(409, {"error": "agent is blinded/collared; terminal stream redacted"})
                return self._terminal_ws(aid, qs.get("start") != "0")
            if path == "/seal/interstitial":
                if self._refuse():
                    return self._json(403, {"error": self._refuse()})
                return self._bytes(seal.interstitial_html(hub.s, qs.get("url") or "").encode("utf-8"), "text/html; charset=utf-8")
            if not path.startswith("/api/"):
                if self._refuse():  # a rebound name never gets the page either
                    return self._json(403, {"error": self._refuse()})
                return self._static(path)

            def route():
                viewer = self.viewer
                viewer_verified = bool(getattr(self, "viewer_verified", False))
                # Never trust an unverified ?from= query parameter to spoof agent identity on reads.
                if viewer:
                    qs["from"] = viewer
                else:
                    qs.pop("from", None)
                me = hub.s.agent(viewer) if viewer else None
                if me and barrier.unlimited(me["project"]):  # the owner's own project sees what the owner sees
                    qs["from"] = viewer
                    me = None
                if me:
                    qs["from"] = viewer
                    if path in ("/api/work", "/api/orphans", "/api/inbox", "/api/messages", "/api/jobs"):
                        if qs.get("project"):
                            hub.context_scope(viewer, pid=qs["project"])
                        qs["project"] = me["project"]
                if path == "/api/overview":
                    view = hub.overview(viewer=viewer, viewer_verified=viewer_verified)
                    if me:
                        out = hub.s.outside(me["project"])
                        if not (barrier.unlimited(me["project"]) or out["read"] or out["write"]):
                            allow = {me["project"]} | set((hub.s.project(me["project"]) or {}).get("reads") or [])
                            view["projects"] = [p for p in view["projects"] if p["id"] in allow]
                        view["agents"] = [a for a in view["agents"] if a["project"] == me["project"] and (
                            not a.get("ghost") or a["id"] == me["id"] or barrier.unlimited(me["project"]))]
                        hide = ghost.ids(hub.s) - {me["id"]}
                        view["decisions"] = [d for d in view["decisions"] if d.get("project") == me["project"]
                                             and d.get("agent") not in hide]
                        view["work"] = [w for w in view["work"] if w.get("project") == me["project"]]
                        if view.get("last_fieldnote") and view["last_fieldnote"].get("project") != me["project"]:
                            view["last_fieldnote"] = None
                        ids = {a["id"] for a in view["agents"]}
                        view["accounts"] = [{**x, "agents": [i for i in x.get("agents", []) if i in ids]}
                                            for x in view.get("accounts", [])]
                    ts = view.pop("ts", None) or now()
                    rest = json.dumps(view, default=str).encode()
                    etag = '"' + hashlib.blake2b(rest, digest_size=12).hexdigest() + '"'
                    if (self.headers.get("If-None-Match") or "").strip() == etag:
                        try:
                            self.send_response(304)
                            self.send_header("ETag", etag)
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                        except (BrokenPipeError, ConnectionResetError):
                            self.close_connection = True
                        return None
                    tail = (b"," + rest[1:]) if len(rest) > 2 else b"}"
                    self._json(200, None, etag=etag, raw_bytes=b'{"ts":' + json.dumps(ts).encode() + tail)
                    return None
                if path == "/api/notifications":
                    if not self.owner_at_keys or self.viewer_verified:
                        raise PermissionError("notifications inbox is strictly owner-only")
                    return 200, hub.notifications()
                if path == "/api/setup":
                    return 200, hub.setup_view()
                if path == "/api/brief":
                    return 200, fleet.brief(hub, max(1, min(float(qs.get("hours", 24)), 24 * 30)),
                                            viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/broadcasts":
                    return 200, {"broadcasts": fleet.broadcasts(hub, float(qs.get("hours", 24)),
                                                                viewer=viewer, viewer_verified=viewer_verified)}
                if path == "/api/work":
                    return 200, fleet.work_list(
                        hub, qs.get("project"), qs.get("status", "open"), qs.get("agent"),
                        viewer=viewer, viewer_verified=viewer_verified,
                    )
                if path == "/api/orphans":
                    pd = int(qs["paused_days"]) if qs.get("paused_days") else orphans.DEFAULT_PAUSED_DAYS
                    sd = int(qs["stale_days"]) if qs.get("stale_days") else orphans.DEFAULT_STALE_WORK_DAYS
                    return 200, orphans.scan(hub, project=qs.get("project") or None, paused_days=pd, stale_work_days=sd)
                m = re.fullmatch(r"/api/work/(\d+)", path)
                if m:
                    return 200, fleet.work_item(hub, m.group(1), viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/inbox":  # the owner's inbox: open decisions and needs, per project
                    got = inbox.items(hub, qs.get("project") or None, viewer=viewer, viewer_verified=viewer_verified)
                    if me:  # what a ghost asked the owner is the owner's to see, not the project's agents'
                        hide = ghost.ids(hub.s) - {me["id"]}
                        for k, v in list(got.items()) if isinstance(got, dict) else []:
                            if isinstance(v, list):
                                got[k] = [x for x in v if not (isinstance(x, dict) and x.get("agent") in hide)]
                        if isinstance(got, list):
                            got = [x for x in got if x.get("agent") not in hide]
                    return 200, got
                m = re.fullmatch(r"/api/decisions/([\w.-]+)/wait", path)
                if m:
                    out = inbox.wait_decision(hub, m.group(1), timeout=float(qs.get("timeout") or 20))
                    return 200, hub._redact_decision_for(out, viewer, viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/decisions/([\w.-]+)", path)
                if m:
                    inbox.expire_blocking(hub)
                    d = hub.s.decision(m.group(1))
                    if not d:
                        raise LookupError(m.group(1))
                    rd = hub._redact_decision_for(d, viewer, viewer_verified=viewer_verified)
                    return 200, hub._redact_decision_for({**rd, **inbox.decision_outcome(rd)}, viewer, viewer_verified=viewer_verified)
                if path == "/api/fleet":  # the inventory: every host, its capacity, jobs, untracked work (docs/FLEET.md)
                    view = hosts.fleet_view(hub)
                    idle = leasedecay.view(hub)  # an idle lease shows how long and what standing it has left
                    for lj in ((view.get("placers") or {}).get("workboard") or {}).get("jobs") or []:
                        if lj.get("id") in idle:
                            lj["idle"] = idle[lj["id"]]
                    if me and not barrier.unlimited(me["project"]):
                        view = barrier.fleet_for(view, me["project"], {a["id"] for a in hub.project_agents(me["project"])})
                    return 200, view
                if path == "/api/fleet/guards":
                    return 200, hosts.guards(hub, "list", qs["host"].split(",") if qs.get("host") else None)
                if path == "/api/fleet/wsl-keepalive":
                    return 200, {"text": hosts.wsl_keepalive(qs.get("distro") or "Ubuntu")}
                if path == "/api/jobs":  # sb jobs
                    return 200, jobs.list_jobs(hub, qs.get("all") == "1", qs.get("project"), qs.get("host"), qs.get("agent"))
                m = re.fullmatch(r"/api/jobs/([\w-]+)", path)
                if m:
                    return 200, jobs.show(hub, m.group(1), int(qs.get("log", 40)))
                if path == "/api/chains":  # sb chain
                    return 200, chains.status(hub, qs.get("pool"), qs.get("all") == "1")
                m = re.fullmatch(r"/api/chains/(\d+)", path)
                if m:
                    return 200, chains.show(hub, int(m.group(1)))
                if path == "/api/autopilot":  # sb autopilot
                    return 200, autopilot.status(hub)
                if path == "/api/credits":  # sb credits (Antigravity extra usage credit balances, burn rate, history)
                    return 200, credits.report(hub, refresh=qs.get("refresh") == "1",
                                               recent_limit=max(1, min(int(qs.get("n", 20)), 200)))
                if path == "/api/vast":  # sb vast (read-only status; controls are owner-only POST)
                    return 200, hub.vast.status()
                if path == "/api/autopilot/results":  # sb autopilot results
                    return 200, autopilot.results(hub, int(qs.get("n", 30)), qs.get("project"))
                if path == "/api/helpers":
                    hub.s.x(helpers.SCHEMA)
                    q, args = "SELECT * FROM helpers", ()
                    if qs.get("parent"):
                        q, args = q + " WHERE parent=?", (qs["parent"],)
                    rows = hub.s.q(q + " ORDER BY created_at DESC LIMIT 50", args)
                    if me:
                        rows = [r for r in rows if (hub.s.agent(r["parent"]) or {}).get("project") == me["project"]]
                    return 200, {"helpers": rows}
                if path == "/api/phone":  # never reachable through the gate (it refuses /api/phone*)
                    return 200, phone.status()
                if path == "/api/subagents":
                    return 200, hub.subagents(max(1, min(float(qs.get("hours", 72)), 24 * 60)), qs.get("model"),
                                              qs.get("agent"), max(1, min(int(qs.get("limit", 20)), 200)))
                if path == "/api/sessions":
                    return 200, hub.search_sessions(qs.get("q", ""), int(qs.get("limit", 30)),
                                                    qs.get("headless") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/context", path)
                if m:
                    if qs.get("q"):
                        return 200, hub.context_search(m.group(1), qs["q"], qs.get("from"), qs.get("limit", 20),
                                                       viewer_verified=viewer_verified)
                    return 200, hub.project_context(m.group(1), qs.get("from"), qs.get("notes", 12),
                                                    viewer_verified=viewer_verified)
                if path == "/api/whoami":  # the caller's own launch note again (sb whoami): who it is, what it may reach
                    me = hub.s.agent(qs.get("from") or "")
                    if not me or me.get("gone"):
                        return 200, {"agent": None, "project": None, "note": "You are not an agent on the Switchboard "
                                     "(the owner's own terminal, or a process the hub does not know)."}
                    eff = hub.s.agent_outside(me)
                    return 200, {"agent": me["id"], "project": me.get("project"), "provider": me["provider"],
                                 "model": me.get("model"), "lead": eff["lead"], "is_lead": eff["is_lead"],
                                 "outside_read": eff["read"], "can_write_outside": eff["write"],
                                 "note": shared.launch_note(me)}
                if path == "/api/context":  # an agent's own project: sb context without --project
                    if qs.get("q"):
                        return 200, hub.context_search(None, qs["q"], qs.get("from"), qs.get("limit", 20),
                                                       viewer_verified=viewer_verified)
                    return 200, hub.project_context(None, qs.get("from"), qs.get("notes", 12),
                                                    viewer_verified=viewer_verified)
                if path == "/api/trust":  # owner: per agent, the claims the hub checked and how many did not hold
                    return 200, claims.ledger(hub.s, float(qs.get("hours") or 168))
                if path == "/api/agents/attest":  # which agents have the attest box ticked
                    return 200, {"agents": [a["id"] for a in hub.s.agents() if not a.get("gone") and claims.required(hub.s, a)]}
                if path == "/api/wiki":  # every project in one table, for routing a question (switchboard/nodes.py)
                    res = nodes.index(hub)
                    if me and not barrier.unlimited(me["project"]):
                        out = hub.s.outside(me["project"])
                        if not (out["read"] or out["write"]):
                            allow = {me["project"]} | set((hub.s.project(me["project"]) or {}).get("reads") or [])
                            res["projects"] = [p for p in res["projects"] if p["project"] in allow]
                    return 200, res
                m = re.fullmatch(r"/api/projects/([\w.-]+)/(wiki|nodes|brief)", path)
                if m and m.group(2) == "wiki":  # the project's live wiki; ?format=md for the page
                    w = nodes.wiki(hub, m.group(1), viewer, viewer_verified=viewer_verified)
                    return 200, ({"project": w["project"], "markdown": nodes.markdown(w)} if qs.get("format") == "md" else w)
                if m and m.group(2) == "nodes":
                    hub.context_scope(qs.get("from"), m.group(1), read=True)
                    return 200, nodes.seats(hub, m.group(1))
                if m:  # what a seat that starts clean is told (?provider= shapes it for that account type)
                    return 200, {"project": m.group(1), "role": qs.get("role"),
                                 "brief": nodes.brief(hub, m.group(1), qs.get("role") or "lead", viewer,
                                                      qs.get("provider") or None, viewer_verified=viewer_verified)}
                if path == "/api/queue/lull":
                    return 200, queues.lull_status(hub)
                if path == "/api/seal":
                    return 200, seal.status(hub.s)
                if path == "/api/seal/receipt":
                    return 200, seal.receipt(hub.s, qs.get("seal_id"))
                if path == "/api/fieldnotes":
                    pid = hub.context_scope(qs.get("from"), qs.get("project"), read=True)
                    return 200, fieldnotes.status(hub, pid)
                if path == "/api/oofda":
                    req_proj = qs.get("project") or None
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            if req_proj and req_proj != me_o["project"]:
                                allowed_reads = set((hub.s.project(me_o["project"]) or {}).get("reads") or [])
                                if req_proj not in allowed_reads:
                                    raise PermissionError(f"cannot read OOFDA state for project {req_proj!r}")
                            else:
                                req_proj = me_o["project"]
                    return 200, oofda.list_cycles(
                        hub.s, project=req_proj,
                        include_all=qs.get("all") in ("1", "true"),
                        limit=int(qs.get("limit") or 30),
                    )
                m = re.fullmatch(r"/api/oofda/([\w.-]+)", path)
                if m:
                    res = oofda.get_cycle(hub.s, m.group(1))
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        cproj = res["cycle"]["project"]
                        if me_o and not barrier.unlimited(me_o["project"]) and cproj != me_o["project"]:
                            allowed_reads = set((hub.s.project(me_o["project"]) or {}).get("reads") or [])
                            if cproj not in allowed_reads:
                                raise PermissionError(f"cannot read OOFDA cycle for project {cproj!r}")
                    return 200, res
                if path == "/api/oodpfa":
                    req_proj = qs.get("project") or None
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            if req_proj and req_proj != me_o["project"]:
                                allowed_reads = set((hub.s.project(me_o["project"]) or {}).get("reads") or [])
                                if req_proj not in allowed_reads:
                                    raise PermissionError(f"cannot read OODPFA state for project {req_proj!r}")
                            else:
                                req_proj = me_o["project"]
                    return 200, oodpfa.list_cycles(
                        hub.s, project=req_proj,
                        include_all=qs.get("all") in ("1", "true"),
                        limit=int(qs.get("limit") or 30),
                    )
                m = re.fullmatch(r"/api/oodpfa/([\w.-]+)", path)
                if m:
                    res = oodpfa.get_cycle(hub.s, m.group(1))
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        cproj = res["cycle"]["project"]
                        if me_o and not barrier.unlimited(me_o["project"]) and cproj != me_o["project"]:
                            allowed_reads = set((hub.s.project(me_o["project"]) or {}).get("reads") or [])
                            if cproj not in allowed_reads:
                                raise PermissionError(f"cannot read OODPFA cycle for project {cproj!r}")
                    return 200, res
                if path == "/api/subagent-lock":
                    return 200, {
                        "policy": subagent_guard.get_policy(hub.s),
                        "recent_blocks": subagent_guard.recent_blocks(
                            limit=int(qs.get("limit") or 25),
                            state_dir=getattr(hub.s, "state_dir", None),
                        ),
                    }
                if path == "/api/provider-ban":
                    return 200, {
                        "policy": provider_ban.get_policy(hub.s),
                        "recent_blocks": provider_ban.recent_blocks(
                            limit=int(qs.get("limit") or 25),
                            state_dir=getattr(hub.s, "state_dir", None),
                        ),
                    }
                if path in ("/api/quota", "/api/accounts"):
                    return 200, quota.GOVERNOR.snapshot(
                        hub,
                        provider=qs.get("provider") or None,
                        providers=qs.get("providers") or None,
                        refresh=qs.get("refresh") in ("1", "true"),
                        max_per_account=int(qs.get("max_per_account", quota.DEFAULT_MAX_PER_ACCOUNT)),
                    )
                if path == "/api/sweeps":
                    return 200, {"sweeps": getattr(hub, "sweeps", spawner.SWEEPS).list_sweeps(project=qs.get("project") or None)}
                m = re.fullmatch(r"/api/sweeps/([\w.-]+)", path)
                if m:
                    return 200, getattr(hub, "sweeps", spawner.SWEEPS).get(m.group(1))
                if path == "/api/collapse":
                    return 200, collapse.status(hub, project=qs.get("project") or None)
                if path == "/api/collapse/stale":
                    days = float(qs["days"]) if qs.get("days") else None
                    return 200, {
                        "config": collapse.stale_config(hub.s),
                        "preview": collapse.collapse_stale_queues(
                            hub, days=days, project=qs.get("project") or None, dry_run=True,
                        ),
                    }
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue", path)
                if m:
                    return 200, queues.list_queue(
                        hub.s, m.group(1), pool=qs.get("pool"), state=qs.get("state"),
                        include_all=qs.get("all") in ("1", "true"),
                        limit=int(qs.get("limit", 200)), include_events=int(qs.get("events", 30)),
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/next", path)
                if m:
                    mp = int(qs["max_priority"]) if qs.get("max_priority") else None
                    return 200, {"project": m.group(1), "item": queues.peek_next(
                        hub.s, m.group(1), pool=qs.get("pool"), kind=qs.get("kind"), max_priority=mp)}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/(\d+)", path)
                if m:
                    return 200, queues.show(hub.s, m.group(1), int(m.group(2)))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.chart(hub.s, pid, division=qs.get("division") or None,
                                             include_all=qs.get("all") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/nogoods", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, {"project": pid, "nogoods": league.list_nogoods(
                        hub.s, pid, division=qs.get("division") or None, include_all=qs.get("all") in ("1", "true"))}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/birds", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.list_birds(hub.s, pid, division=qs.get("division") or None,
                                                  include_all=qs.get("all") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/pending", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.pending_jobs(hub.s, pid, hours=float(qs.get("hours") or 48), limit=int(qs.get("limit") or 25))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/loop", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.get_loop(hub.s, pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/corridor", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.get_corridor(hub.s, pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/pockets", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.list_pockets(hub.s, pid, division=qs.get("division") or None,
                                                    include_closed=qs.get("all") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/advisories", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    lim = int(qs["limit"]) if qs.get("limit") else league.ADVISORY_MAX_SURFACED
                    return 200, league.list_advisories(hub.s, pid, division=qs.get("division") or None,
                                                       status=qs.get("status") or "OPEN",
                                                       include_all=qs.get("all") in ("1", "true"), limit=lim)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/advisories/([\w.-]+)", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.get_advisory(hub.s, pid, m.group(2))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/tattles", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.list_tattles(hub.s, pid, include_all=qs.get("all") in ("1", "true"),
                                                    limit=int(qs.get("limit") or 20))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/blind-review", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, blind_review.status_view(hub.s, pid, limit=int(qs.get("limit") or 10))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/blind-review/([\w.-]+)", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, blind_review.get_trio(hub.s, pid, m.group(2), include_packets=qs.get("packets") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, shape_radio.status_view(hub, pid, include_all=qs.get("all") in ("1", "true"), limit=int(qs.get("limit") or 20))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/wakeup", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    cfg = shape_radio.get_config(hub.s, pid)
                    return 200, shape_radio.build_wakeup_brief(hub.s, pid, max_items=int(qs.get("limit") or cfg["max_wakeup_brief_items"]))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/evidence", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, {"schema": shape_radio.SCHEMA_VERSION, "project": pid,
                                 "evidence": shape_radio.list_evidence_records(hub.s, pid, division=qs.get("division") or None,
                                                                               include_retracted=qs.get("all") in ("1", "true"),
                                                                               limit=int(qs.get("limit") or 50))}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/sop", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, sop_metrics.status_view(hub.s, pid, division=qs.get("division") or None)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/sop/replay", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    div = qs.get("division") or ""
                    if not div:
                        raise ValueError("division query parameter is required for sop/replay")
                    return 200, sop_metrics.division_report(hub.s, pid, div)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, obs_indist.status_view(
                        hub, pid, include_all=qs.get("all") in ("1", "true"),
                        limit=int(qs.get("limit") or 20),
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist/wake-brief", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, obs_indist.wake_brief_view(hub.s, pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, local_checks.status_view(hub.s, pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/([\w.-]+)/latest", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, local_checks.latest_view(hub.s, pid, m.group(2))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/([\w.-]+)/runs", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, local_checks.runs_view(
                        hub.s, pid, m.group(2),
                        completed_only=qs.get("completed_only") in ("1", "true"),
                        limit=int(qs.get("limit") or 20),
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/views", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league_views.list_views(hub.s, pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/views/([\w.-]+)", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league_views.get_view(hub.s, pid, m.group(2))
                if path == "/api/league/index":
                    return 200, league.build_index(hub.s, hub=hub, project=qs.get("project") or None)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/index", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, league.build_index(hub.s, hub=hub, project=pid)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/records", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, gym.list_records(hub.s, pid, kind=qs.get("kind") or None,
                                                 status=qs.get("status") or None, limit=int(qs.get("limit") or 200))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/records/([\w.-]+)", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, gym.get_record(hub.s, pid, m.group(2))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/links", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, {"project": pid, "links": gym.list_links(hub.s, pid, target_id=qs.get("target") or None)}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/events", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, gym.list_events(hub.s, pid, since_cursor=int(qs.get("since") or 0),
                                                limit=int(qs.get("limit") or 200))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/profiles", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, launch_profiles.list_profiles(hub.s, pid, include_retired=qs.get("all") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/profiles/([\w.-]+)", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, launch_profiles.get_profile(hub.s, pid, m.group(2))
                if path == "/api/axiom/status":
                    return 200, coprocessor_axiom.status(hub.s, project=qs.get("project") or None)
                if path == "/api/axiom/schema":
                    return 200, coprocessor_axiom.schema()
                m = re.fullmatch(r"/api/projects/([\w.-]+)/axiom/status", path)
                if m:
                    pid = hub.context_scope(viewer, m.group(1), read=True)
                    return 200, coprocessor_axiom.status(hub.s, project=pid)
                if path == "/api/schedules":
                    return 200, schedules.list_schedules(hub.s, project=qs.get("project") or None,
                                                         include_all=qs.get("all") in ("1", "true"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/memory", path)  # project memory (switchboard/memory.py)
                if m or path == "/api/memory":
                    return 200, memory.view(hub, m.group(1) if m else None, qs.get("from"), qs.get("n", 8),
                                            viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/memory/(\d+)", path)
                if m:
                    return 200, memory.entry(hub, m.group(1), qs.get("from"), qs.get("tail", 0), qs.get("at", 0),
                                             qs.get("around", 2), viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/memory/versions", path)  # owner only
                if m:
                    return 200, memory.versions(hub, m.group(1), viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/memory/usage":  # owner only, like /api/retention: not in barrier.AGENT_ROUTES
                    return 200, memory.usage(hub.s)
                if path == "/api/retention":
                    return 200, retention.view(hub)
                if path == "/api/insights":  # owner only (not in barrier.AGENT_ROUTES): usage across every agent
                    return 200, hub.insights.view(qs.get("range", "7d"), qs.get("project") or None)
                if path == "/api/tokenrate":  # cross-provider token-rate + coupled verified progress (aggregate only)
                    return 200, tokenrate.cached_aggregate(
                        hub,
                        hours=int(qs.get("hours", 24)),
                        bucket_hours=int(qs.get("bucket_hours", 2)),
                        project=qs.get("project") or None,
                        account=qs.get("account") or None,
                        provider=qs.get("provider") or None,
                        fresh=qs.get("fresh") in ("1", "true"),
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/team", path)
                if m:  # owner only: the project's agents and the traffic between them (the Team view)
                    return 200, team.view(hub, m.group(1), qs.get("hours", 24),
                                          viewer=viewer, viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/memfiles", path)
                if m:  # owner only: the project's auto-memory files, who wrote each, and its outlines
                    return 200, rewind.memory_files(hub, m.group(1), qs.get("agent") or None)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/moments", path)
                if m:  # owner only: the points an agent can be rewound to
                    if collar.is_redacted(hub, m.group(1), viewer, verified=viewer_verified):
                        raise PermissionError("agent is blinded/collared; transcript redacted")
                    return 200, rewind.moments(hub, m.group(1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/records", path)
                if m:  # owner only: every entry of one of its conversations, to pick one to edit
                    if collar.is_redacted(hub, m.group(1), viewer, verified=viewer_verified):
                        raise PermissionError("agent is blinded/collared; transcript redacted")
                    return 200, rewind.records(hub, m.group(1), qs.get("session") or None, qs.get("before"),
                                               qs.get("limit", 60))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/record", path)
                if m:  # owner only: one record of a transcript, ready to edit
                    if collar.is_redacted(hub, m.group(1), viewer, verified=viewer_verified):
                        raise PermissionError("agent is blinded/collared; transcript redacted")
                    return 200, rewind.record(hub, m.group(1), qs.get("session") or None, qs.get("at", -1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/trace", path)
                if m:  # owner only: one agent's context over its session (the Context view)
                    if collar.is_redacted(hub, m.group(1), viewer, verified=viewer_verified):
                        raise PermissionError("agent is blinded/collared; transcript redacted")
                    return 200, hub.agent_trace(m.group(1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/context", path)
                if m:
                    return 200, hub.agent_context(m.group(1), qs.get("from"), qs.get("n", 12),
                                                  qs.get("tools") in ("1", "true"), viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/projects/([\w.-]+)", path)
                if m:
                    d = hub.project_detail(m.group(1), viewer=viewer, viewer_verified=viewer_verified)
                    if not d:
                        raise LookupError(m.group(1))
                    return 200, d
                m = re.fullmatch(r"/api/agents/([\w.-]+)/chat", path)
                if m:
                    a = hub.s.agent(m.group(1))
                    if not a:
                        raise LookupError(m.group(1))
                    if collar.is_redacted(hub, a["id"], viewer, verified=viewer_verified):
                        return 200, {"entries": [], "has_more": False, "redacted": True}
                    p = discovery.transcript_path(a["provider"], a["session_id"])
                    chat = transcript.read_chat(p, a["provider"], int(qs.get("limit", 40)),
                                                qs.get("before"), qs.get("after"))
                    out = []
                    for ent in chat["entries"]:
                        n = ent.pop("n_images", 0)
                        ent["images"] = [{"url": f"/api/agents/{a['id']}/image?entry={ent['id']}&n={k}"}
                                         for k in range(n)]
                        if ent["role"] != "user":
                            out.append(ent)
                            continue
                        for k, (frm, reply, text) in enumerate(transcript.senders(ent["text"])):  # who said it
                            out.append({**ent, "text": text, "from": frm, "reply": reply, "part": k,
                                        "images": ent["images"] if k == 0 else []})
                    chat["entries"] = out
                    return 200, chat
                m = re.fullmatch(r"/api/agents/([\w.-]+)/image", path)
                if m:
                    a = hub.s.agent(m.group(1))
                    if not a or not a["session_id"]:
                        raise LookupError(m.group(1))
                    if collar.is_redacted(hub, a["id"], viewer, verified=viewer_verified):
                        raise PermissionError("agent is blinded/collared; image redacted")
                    p = discovery.transcript_path(a["provider"], a["session_id"])
                    data, media = transcript.image_at(p, a["provider"], qs.get("entry"), qs.get("n", 0))
                    return self._bytes(data, media)
                if path == "/api/omni/health":
                    return 200, ingine.health(hub.s, force=bool(qs.get("refresh")))
                if path == "/api/omni/state":
                    return 200, hub.omni.state(qs.get("scope") or qs.get("agent") or omni.GLOBAL_SCOPE,
                                               limit=min(int(qs.get("limit", 60)), 200),
                                               project=qs.get("project") or None,
                                               viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/omni/stream":
                    return self._omni_sse(qs.get("scope") or qs.get("agent") or omni.GLOBAL_SCOPE,
                                          project=qs.get("project") or None,
                                          viewer=viewer, viewer_verified=viewer_verified)
                m = re.fullmatch(r"/api/ledger/([\w.-]+)", path)
                if m:
                    scope = m.group(1)
                    if me and not barrier.unlimited(me["project"]) and scope not in (me["project"], me["id"]):
                        raise PermissionError(f"agent {me['id']} may only read ledger scope {me['project']!r}")
                    limit = min(int(qs.get("limit", 100)), 500)
                    st = ledger.materialized_state(scope)
                    return 200, {
                        "scope": scope,
                        "chain": ledger.verify_chain(scope),
                        "state": st,
                        "entries": ledger.read_entries(scope, limit=limit),
                    }
                m = re.fullmatch(r"/api/ledger/([\w.-]+)/(render|verify|lessons|proposals)", path)
                if m:
                    scope, action = m.group(1), m.group(2)
                    if me and not barrier.unlimited(me["project"]) and scope not in (me["project"], me["id"]):
                        raise PermissionError(f"agent {me['id']} may only read ledger scope {me['project']!r}")
                    if action == "verify":
                        return 200, ledger.verify_chain(scope)
                    if action == "render":
                        mt = min(max(64, int(qs.get("max_tokens", 1000))), 8000)
                        q = qs.get("query") or ""
                        return 200, {"scope": scope, "max_tokens": mt,
                                     "text": ledger.render_verified_state(scope, max_tokens=mt, query=q)}
                    if action == "lessons":
                        q = qs.get("query") or ""
                        k = min(max(1, int(qs.get("top_k", 5))), 20)
                        return 200, {"scope": scope, "query": q,
                                     "lessons": ledger.retrieve_verified_lessons(scope, query=q, top_k=k)}
                    return 200, {"scope": scope,
                                 "proposals": ledger.read_proposals(scope, limit=min(int(qs.get("limit", 50)), 200))}
                if path == "/api/branches":
                    bscope = qs.get("scope")
                    if me and not barrier.unlimited(me["project"]):
                        bscope = me["project"]
                    return 200, {"branches": branches.list_searches(limit=min(int(qs.get("limit", 20)), 100), scope=bscope)}
                m = re.fullmatch(r"/api/branches/([\w.-]+)", path)
                if m:
                    rec = branches.get_search(m.group(1))
                    if me and not barrier.unlimited(me["project"]) and rec.get("scope") not in (me["project"], me["id"]):
                        raise PermissionError(f"agent {me['id']} may only read branch searches in project {me['project']!r}")
                    return 200, rec
                m = re.fullmatch(r"/api/media/([\w.-]+)", path)
                if m:
                    # F15b + V5-S2-06: validate and open/snapshot under _COLLAR_LOCK, release lock BEFORE socket write.
                    m_fd, m_preloaded, m_size, m_type, m_path, m_gen = None, None, 0, None, None, None
                    with collar._COLLAR_LOCK:
                        meta, mstatus = ingine.media_meta_checked(m.group(1))
                        if mstatus == "missing":
                            raise LookupError(m.group(1))
                        if mstatus != "ok":
                            return 403, {"error": "media metadata unreadable or invalid"}
                        err = hub._media_access_error(meta, viewer=viewer, viewer_verified=viewer_verified, me=me)
                        if err:
                            return 403, {"error": err}
                        m_gen = collar.generation(hub)
                        m_path = meta["path"]
                        m_type = meta["media_type"]
                        import stat as _stat
                        flags_r = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                        try:
                            m_fd = os.open(m_path, flags_r)
                            mst = os.fstat(m_fd)
                            if not _stat.S_ISREG(mst.st_mode):
                                os.close(m_fd)
                                m_fd = None
                                return 403, {"error": "media file unavailable"}
                            m_size = mst.st_size
                            if m_size <= 16 * 1024 * 1024:
                                try:
                                    mf = os.fdopen(m_fd, "rb")
                                except Exception:
                                    os.close(m_fd)
                                    m_fd = None
                                    raise
                                m_fd = None
                                with mf:
                                    m_preloaded = mf.read()
                        except FileNotFoundError:
                            raise LookupError(m.group(1))
                        except OSError:
                            if m_fd is not None:
                                try:
                                    os.close(m_fd)
                                except OSError:
                                    pass
                            return 403, {"error": "media file unavailable"}
                    return self._media_file(
                        m_path, m_type, fd=m_fd, size=m_size, preloaded=m_preloaded, start_gen=m_gen,
                    )
                m = re.fullmatch(r"/api/uploads/([\w.-]+)", path)
                if m:
                    uid = m.group(1)
                    # F15a + V5-S2-06 + V7-S2-03: validate sidecar, message links, collar/project, and read bytes
                    # non-blockingly under _COLLAR_LOCK, releasing the lock BEFORE writing to the client socket.
                    with collar._COLLAR_LOCK:
                        p, media = upload_path(uid)
                        if not p:
                            raise LookupError(uid)
                        err = hub.upload_access_error(uid, viewer=viewer, viewer_verified=viewer_verified, me=me)
                        if err:
                            return 403, {"error": err}
                        import stat as _stat
                        flags_r = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                        try:
                            ufd = os.open(p, flags_r)
                            try:
                                ust = os.fstat(ufd)
                                if not _stat.S_ISREG(ust.st_mode):
                                    return 403, {"error": "upload file unavailable"}
                                uf = os.fdopen(ufd, "rb")
                                ufd = None
                            finally:
                                if ufd is not None:
                                    os.close(ufd)
                            with uf:
                                raw_bytes = uf.read()
                        except FileNotFoundError:
                            raise LookupError(uid)
                        except OSError:
                            return 403, {"error": "upload file unavailable"}
                    return self._bytes(raw_bytes, media)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/events", path)
                if m:
                    return 200, {"events": hub.agent_events(
                        m.group(1), int(qs.get("after", 0)), min(int(qs.get("limit", 200)), 1000),
                        viewer=viewer, viewer_verified=viewer_verified,
                    )}
                m = re.fullmatch(r"/api/agents/([\w.-]+)", path)
                if m:
                    a = hub.s.agent(m.group(1))
                    if not a:
                        raise LookupError(m.group(1))
                    return 200, hub.agent_view(a, viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/agents":
                    use = hub.handoff.cached_usage()
                    return 200, {"agents": [hub.agent_view(a, use=use, viewer=viewer, viewer_verified=viewer_verified)
                                            for a in hub.s.agents() if not me or (
                        a["project"] == me["project"] and (not a.get("ghost") or a["id"] == me["id"]
                                                           or barrier.unlimited(me["project"])))]}
                m = re.fullmatch(r"/api/agents/([\w.-]+)/queue", path)
                if m:
                    return 200, hub.pending_messages(m.group(1), viewer=viewer, viewer_verified=viewer_verified)
                if path == "/api/airlock":
                    return 200, {
                        "policy": airlock.settings(hub.s),
                        "open_breaks": airlock.list_breaks(hub.s, state="open"),
                    }
                if path == "/api/airlock/breaks":
                    return 200, {
                        "breaks": airlock.list_breaks(
                            hub.s,
                            state=qs.get("state"),
                            src=qs.get("src"),
                            dst=qs.get("dst"),
                            limit=int(qs.get("limit") or 50),
                        )
                    }
                m = re.fullmatch(r"/api/airlock/breaks/([\w.-]+)", path)
                if m:
                    brk = airlock.get_break(hub.s, m.group(1))
                    if not brk:
                        raise LookupError(m.group(1))
                    return 200, brk
                if path == "/api/messages":
                    return 200, {"messages": [hub._redact_msg_for(x, viewer, viewer_verified=viewer_verified) for x in hub.s.messages(
                        qs.get("agent"), qs.get("state"), min(int(qs.get("limit", 50)), 500))
                        if not me or (hub.s.agent(x["to_agent"]) or {}).get("project") == me["project"]]}
                m = re.fullmatch(r"/api/messages/([\w.-]+)", path)
                if m:
                    x = hub.s.message(m.group(1))
                    if not x:
                        raise LookupError(m.group(1))
                    return 200, hub._redact_msg_for(x, viewer, viewer_verified=viewer_verified)
                raise LookupError(path)

            self._guard(route)

        def do_POST(self):
            path = urlparse(self.path).path

            def route():
                if path == "/api/auth":
                    c = self._caller
                    # F03-AUTH-PEER: explicitly reject unresolved peers, incomplete ancestry, and any agent process.
                    if (not c or c.pid is None or c.unmanaged or c.verified or c.agent
                            or not getattr(c, "ancestry_complete", False)):
                        return 403, {"error": "owner authentication is not available to unresolved or agent processes"}
                    peer_uid = barrier._socket_uid(self.client_address[1], self.server.server_port)
                    if peer_uid is None or int(peer_uid) != os.getuid():
                        return 403, {"error": "owner authentication requires verified matching local UID"}
                    n = int(self.headers.get("Content-Length") or 0)
                    raw_b = json.loads(self.rfile.read(n) or b"{}") if n else {}
                    if not isinstance(raw_b, dict):
                        return 403, {"error": "invalid owner authentication payload"}
                    # OWNER-AUTH-CREDENTIAL-FORMS: accept explicit JSON token, else valid header OR sb_owner cookie.
                    if "token" in raw_b:
                        tok_ok = barrier.verify_owner_token(raw_b.get("token"), getattr(hub, "owner_token", None))
                    else:
                        tok_ok = self._owner_token_valid()
                    if not tok_ok:
                        return 403, {"error": "invalid owner token"}
                    cookie = f"{barrier.OWNER_COOKIE}={hub.owner_token}; Path=/; HttpOnly; SameSite=Strict"
                    self._json(200, {"ok": True}, extra_headers=(("Set-Cookie", cookie),))
                    return None
                if path == "/api/uploads":
                    n = int(self.headers.get("Content-Length") or 0)
                    collar.check_egress(hub, self.actor, "uploads", byte_len=n)
                    if n > 15 * 1024 * 1024:
                        raise ValueError("image must be 15 MB or smaller")
                    media = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    raw_data = self.rfile.read(n)
                    # F04-TOCTOU: linearize egress check with durable save under _COLLAR_LOCK after reading body.
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "uploads", byte_len=len(raw_data))
                        ag_up = hub.s.agent(self.viewer) if (self.viewer_verified and self.viewer) else None
                        return 200, save_upload(
                            raw_data, media,
                            agent_id=self.actor,
                            project_id=(ag_up or {}).get("project"),
                        )
                if path == "/api/omni/upload":
                    n = int(self.headers.get("Content-Length") or 0)
                    collar.check_egress(hub, self.actor, "media_upload", byte_len=n)
                    if n > ingine.MAX_MEDIA_BYTES:
                        raise ValueError("media file exceeds 200 MB limit")
                    media = (self.headers.get("X-Media-Type") or self.headers.get("Content-Type") or
                             "application/octet-stream").split(";")[0].strip().lower()
                    qs_u = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                    raw_data = self.rfile.read(n)
                    # F04-TOCTOU + F15b: recheck egress under _COLLAR_LOCK and record trusted uploader separately from scope.
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "media_upload", byte_len=len(raw_data))
                        req_scope = qs_u.get("agent") or self.headers.get("X-Scope") or omni.GLOBAL_SCOPE
                        req_proj = qs_u.get("project") or self.headers.get("X-Project")
                        me_up = hub.s.agent(self.viewer) if (self.viewer_verified and self.viewer) else None
                        if me_up and not barrier.unlimited(me_up["project"]):
                            if req_proj and req_proj != me_up["project"]:
                                raise PermissionError("cannot upload media into another project")
                            req_proj = me_up["project"]
                            if req_scope not in (omni.GLOBAL_SCOPE, me_up["id"]):
                                sc_ag = hub.s.agent(req_scope)
                                if sc_ag and sc_ag.get("project") != me_up["project"]:
                                    raise PermissionError("cannot upload media into another project's scope")
                        proj_final = req_proj or (me_up.get("project") if me_up else None) or "switchboard"
                        return 200, ingine.save_media(
                            raw_data, media,
                            project=proj_final,
                            agent=req_scope,
                            name=self.headers.get("X-Filename") or qs_u.get("name"),
                            uploaded_by=self.actor,
                            scope=req_scope,
                        )
                if path == "/api/omni/transcribe":
                    n = int(self.headers.get("Content-Length") or 0)
                    collar.check_egress(hub, self.actor, "media_transcribe", byte_len=n)
                    if n <= 0 or n > 25 * 1024 * 1024:
                        raise ValueError("audio clip must be between 1 byte and 25 MB")
                    media = (self.headers.get("X-Media-Type") or self.headers.get("Content-Type") or
                             "audio/webm").split(";")[0].strip().lower()
                    qs_t = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                    url = ingine.endpoint_url(hub.s)
                    raw_data = self.rfile.read(n)
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "media_transcribe", byte_len=len(raw_data))
                        return 200, ingine.transcribe(
                            url, qs_t.get("agent") or omni.GLOBAL_SCOPE,
                            raw_data, content_type=media,
                            filename=self.headers.get("X-Filename") or "voice.webm",
                        )
                b = self._body()
                if path == "/api/omni/prompt":
                    blen = len(json.dumps(b, default=str).encode("utf-8"))
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "omni", byte_len=blen)
                        egress_gen = collar.generation(hub)
                    # V5-S2-06 + V8-S2-01: release outer _COLLAR_LOCK BEFORE OmniBus.submit() so worker
                    # startup handoff (`ready_ev.wait()`) never deadlocks and routed `Hub.send(mode='interrupt')`
                    # never executes `Runner._interrupt_io()` while holding `_COLLAR_LOCK`.
                    return 200, hub.omni.submit(
                        b, actor=self.actor, viewer_verified=bool(self.viewer_verified),
                        expected_gen=egress_gen, check_sender_egress=True,
                    )
                if path == "/api/omni/cancel":
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "omni")
                        return 200, hub.omni.cancel(b.get("agent") or b.get("scope") or omni.GLOBAL_SCOPE)
                m = re.fullmatch(r"/api/media/([\w.-]+)/save", path)
                if m:
                    blen = len(json.dumps(b, default=str).encode("utf-8"))
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "media_save", byte_len=blen)
                        meta, mstatus = ingine.media_meta_checked(m.group(1))
                        if mstatus == "missing":
                            raise LookupError(m.group(1))
                        if mstatus != "ok":
                            return 403, {"error": "media metadata unreadable or invalid"}
                        me_m = hub.s.agent(self.viewer) if (self.viewer_verified and self.viewer) else None
                        if me_m and barrier.unlimited(me_m["project"]):
                            me_m = None
                        err = hub._media_access_error(
                            meta, viewer=self.viewer,
                            viewer_verified=bool(self.viewer_verified), me=me_m,
                        )
                        if err:
                            return 403, {"error": err}
                        pid = b.get("project")
                        aid = b.get("agent")
                        cwd = None
                        if aid and hub.s.agent(aid):
                            cwd = hub.s.agent(aid).get("cwd")
                        elif pid and hub.s.project(pid):
                            cwd = hub.ensure_project_dir(pid)
                        else:
                            cwd = config.workspace()
                        return 200, ingine.save_media_to_project(
                            m.group(1), cwd, b.get("filename"),
                            hub=hub, viewer=self.viewer,
                            viewer_verified=bool(self.viewer_verified), me=me_m,
                        )
                m = re.fullmatch(r"/api/agents/([\w.-]+)/interrupt", path)
                if m:
                    if not hub.s.agent(m.group(1)):
                        raise LookupError(m.group(1))
                    # V5-S2-06: commit interrupt state under _COLLAR_LOCK, release lock BEFORE pipe/kill/tmux I/O.
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "agent_action", to_target=m.group(1))
                        collar.check_lock_action(hub, m.group(1), "interrupt")
                        io_handles = hub.r.interrupt_locked(m.group(1))
                    hub.r._interrupt_io(io_handles)
                    return 200, hub.agent_view(hub.s.agent(m.group(1)), viewer=self.viewer,
                                               viewer_verified=bool(self.viewer_verified))
                if path == "/api/messages":
                    return 200, hub.send(b, viewer=self.viewer,
                                         viewer_verified=bool(getattr(self, "viewer_verified", False)))
                if path == "/api/broadcast":
                    return 200, fleet.broadcast(hub, b)
                if path == "/api/work":
                    collar.check_egress(hub, self.viewer or b.get("from"), "work",
                                        byte_len=len(str(b.get("title") or b.get("detail") or "").encode("utf-8")))
                    return 200, fleet.work_add(hub, b)
                if path == "/api/orphans/prompt":
                    return 200, orphans.prompt_if_due(hub, force=bool(b.get("force")), project=b.get("project") or None)
                if path == "/api/fleet/halt":  # sb halt: flag every host, stop tracked jobs, --workloads disables matches
                    return 200, hosts.halt(hub, b.get("from") or "owner", b.get("reason") or "", b.get("hosts") or None,
                                           bool(b.get("workloads")))
                if path == "/api/fleet/resume":
                    return 200, hosts.resume(hub, b.get("from") or "owner", b.get("hosts") or None)
                if path == "/api/fleet/guards":
                    act = b.get("action") or "install"
                    if act not in ("install", "remove"):
                        raise ValueError("action is install or remove")
                    return 200, hosts.guards(hub, act, b.get("hosts") or None)
                if path == "/api/fleet/probe":  # sb fleet check: probe now instead of waiting for the loop
                    return 200, {"results": hosts.tick(hub), "fleet": hosts.fleet_view(hub)}
                if path == "/api/fleet/hosts":  # sb fleet add-host: probe first, then write the hosts file
                    return 200, hosts.add_host(b)
                if path == "/api/jobs":  # sb run: the one way to launch work (docs/FLEET.md)
                    actor = self.viewer or b.get("from") or b.get("agent")
                    collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    if self.viewer:
                        b["agent"] = self.viewer
                        me_j = hub.s.agent(self.viewer)
                        if me_j and not barrier.unlimited(me_j["project"]):
                            b["project"] = me_j["project"]
                    proj_j = b.get("project") or (hub.s.agent(b.get("agent")) or {}).get("project")
                    oofda.check_launch_gate(hub.s, proj_j, action="sb run (POST /api/jobs)", actor=actor or "owner")
                    oodpfa.check_launch_gate(hub.s, proj_j, action="sb run (POST /api/jobs)", actor=actor or "owner")
                    return 200, jobs.submit(hub, b)
                if path == "/api/jobs/adopt":
                    actor = self.viewer or b.get("from") or b.get("agent")
                    collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    return 200, jobs.adopt(hub, b)
                m = re.fullmatch(r"/api/jobs/([\w-]+)/stop", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "jobs", byte_len=len(str(b.get("reason") or "").encode("utf-8")))
                    return 200, jobs.stop(hub, m.group(1), actor, b.get("reason") or "")
                if path == "/api/chains":  # sb chain add
                    actor = self.viewer or b.get("from") or b.get("agent")
                    collar.check_egress(hub, actor, "chain", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    if self.viewer:
                        b["agent"] = self.viewer
                        me_c = hub.s.agent(self.viewer)
                        if me_c and not barrier.unlimited(me_c["project"]):
                            b["project"] = me_c["project"]
                    proj_c = b.get("project") or (hub.s.agent(b.get("agent")) or {}).get("project")
                    oofda.check_launch_gate(hub.s, proj_c, action="sb chain add", actor=actor or "owner")
                    oodpfa.check_launch_gate(hub.s, proj_c, action="sb chain add", actor=actor or "owner")
                    return 200, chains.add(hub, b)
                if path == "/api/chains/tick":
                    return 200, chains.tick(hub)
                if path == "/api/autopilot":  # owner / switchboard maintainers only
                    cfg = autopilot.set_settings(hub.s, b)
                    cg = autopilot.sync_credit_guard(hub)
                    return 200, {"settings": cfg, "credit_guard": cg}
                if path == "/api/autopilot/run":
                    return 200, autopilot.tick(hub)
                if path == "/api/credits/config":  # owner / switchboard maintainers: set optional USD per 1k credits
                    if "usd_per_1k" in b:
                        val = b["usd_per_1k"]
                        if val is None or val == "":
                            hub.s.set_setting("agy_credit_usd_per_1k", None)
                        else:
                            fval = float(val)
                            if fval < 0:
                                raise ValueError("usd_per_1k must be >= 0")
                            hub.s.set_setting("agy_credit_usd_per_1k", fval)
                    return 200, credits.report(hub, refresh=bool(b.get("refresh")))
                if path == "/api/vast/toggle":  # owner / switchboard maintainers only
                    st = hub.vast.toggle(bool(b.get("enabled")), destroy_now=bool(b.get("destroy")))
                    hub.vast.wake()
                    return 200, st
                if path == "/api/vast/config":  # owner / switchboard maintainers only
                    vast.set_settings(hub.s, b)
                    hub.vast.wake()
                    return 200, hub.vast.status()
                if path == "/api/vast/destroy":  # owner / switchboard maintainers only
                    return 200, hub.vast.destroy_target(b.get("target"), b.get("reason") or "owner requested destroy")
                if path == "/api/vast/tick":  # owner / switchboard maintainers only
                    hub.vast.wake()
                    return 200, hub.vast.status()
                if path == "/api/queue/lull":
                    collar.check_egress(hub, self.viewer or b.get("from"), "queue",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    ag = hub.s.agent(self.viewer) if self.viewer else None
                    scope = ag["project"] if (ag and not barrier.unlimited(ag["project"])) else None
                    return 200, queues.set_lull_config(hub.s, b, project_scope=scope)
                if path == "/api/seal/arm":  # owner / switchboard maintainers only
                    return 200, seal.arm(
                        hub.s, ttl_s=b.get("ttl_s"), ttl_minutes=b.get("ttl_minutes"),
                        allowlist=b.get("allowlist"), note=b.get("note") or "", reason=b.get("reason") or "",
                        actor=self.viewer or b.get("actor") or "owner",
                        policy_sha256=b.get("policy_sha256"), ruleset_sha256=b.get("ruleset_sha256"),
                    )
                if path == "/api/seal/break":  # owner / desktop browser surface / switchboard maintainers only
                    return 200, seal.break_glass(
                        hub.s, reason=b.get("reason") or "owner clicked break-glass button",
                        actor=self.viewer or b.get("actor") or "owner",
                        source=b.get("source") or "interstitial",
                        blocked_url=b.get("blocked_url") or "",
                    )
                if path in ("/api/seal/disarm", "/api/seal/release"):  # owner / switchboard maintainers only
                    return 200, seal.disarm(
                        hub.s, reason=b.get("reason") or "blind window completed",
                        actor=self.viewer or b.get("actor") or "owner",
                    )
                if path == "/api/seal/witness":  # owner / witness / switchboard maintainers only
                    return 200, seal.witness(
                        hub.s, policy_sha256=b.get("policy_sha256"), ruleset_sha256=b.get("ruleset_sha256"),
                        unsealed_browsers=b.get("unsealed_browsers"),
                        non_allowlisted_sockets=b.get("non_allowlisted_sockets"),
                        main_pid=b.get("main_pid"), mismatches_extra=b.get("mismatches"),
                        source=b.get("source") or "witness",
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue", path)
                if m:
                    actor = self.viewer or b.get("from") or b.get("requested_by") or "owner"
                    collar.check_egress(hub, self.viewer or b.get("from"), "queue",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    oofda.check_launch_gate(hub.s, m.group(1), action="sb queue add", actor=actor)
                    oodpfa.check_launch_gate(hub.s, m.group(1), action="sb queue add", actor=actor)
                    if self.viewer:
                        b["requested_by"] = self.viewer
                    res = queues.enqueue(hub.s, m.group(1), b, actor=actor)
                    if vast.is_vast_pool(res.get("pool")):
                        hub.vast.wake()
                    return 200, res
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/claim", path)
                if m:
                    actor = self.viewer or b.get("from") or b.get("claimed_by") or "owner"
                    collar.check_egress(hub, self.viewer or b.get("from"), "queue",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    item = queues.claim(
                        hub.s, m.group(1), actor=actor, pool=b.get("pool"), kind=b.get("kind"),
                        max_priority=b.get("max_priority"), item_id=b.get("id"),
                        lease_s=b.get("lease_s") or queues.DEFAULT_LEASE_S,
                    )
                    return 200, {"project": m.group(1), "item": item}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/(\d+)/(start|heartbeat|done|fail|cancel|pause|resume|release|retry)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "queue", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    if m.group(3) in ("start", "resume"):
                        oofda.check_launch_gate(hub.s, m.group(1), action=f"sb queue {m.group(3)}", actor=actor)
                        oodpfa.check_launch_gate(hub.s, m.group(1), action=f"sb queue {m.group(3)}", actor=actor)
                    res = queues.transition(hub.s, m.group(1), int(m.group(2)), m.group(3), b, actor=actor)
                    if vast.is_vast_pool(res.get("pool")):
                        hub.vast.wake()
                    return 200, res
                m = re.fullmatch(r"/api/chains/pools/([\w.-]+)", path)
                if m:
                    collar.check_egress(hub, self.actor, "chain",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    return 200, chains.upsert_pool(hub, m.group(1), b, actor=self.actor)
                m = re.fullmatch(r"/api/chains/(\d+)/(pause|resume|cancel|retry)", path)
                if m:
                    tid, act = int(m.group(1)), m.group(2)
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "chain", byte_len=len(act.encode("utf-8")))
                    me_c = hub.s.agent(self.viewer) if self.viewer else None
                    if me_c and not barrier.unlimited(me_c["project"]):
                        cur_t = chains.show(hub, tid)
                        if cur_t.get("project") and cur_t["project"] != me_c["project"]:
                            raise PermissionError(f"chain #{tid} belongs to project {cur_t['project']}")
                    return 200, chains.action(hub, tid, act, actor)
                m = re.fullmatch(r"/api/messages/([\w.-]+)/cancel", path)
                if m:
                    collar.check_egress(hub, self.actor, "message_cancel")
                    return 200, hub.cancel_message(
                        m.group(1), viewer=self.viewer,
                        viewer_verified=bool(self.viewer_verified),
                    )
                m = re.fullmatch(r"/api/messages/([\w.-]+)/retry", path)
                if m:
                    with collar._COLLAR_LOCK:
                        x = hub.s.message(m.group(1))
                        if not x:
                            raise LookupError(m.group(1))
                        collar.check_egress(hub, self.actor, "message_retry", to_target=x["to_agent"])
                        if self.viewer and x["state"] == "held":
                            raise PermissionError("that message was held by the project barrier; only the owner releases it")
                        if x["state"] in ("failed", "held"):
                            frm_x = x.get("from_agent")
                            is_own_x = frm_x in (None, "owner")
                            sid_x = None if frm_x in (None, "owner", "system") else frm_x
                            atts_x = json.loads(x.get("attachments") or "[]")
                            chk_x = collar.check_send(hub, sid_x, x["to_agent"], x.get("body") or "", atts_x, is_owner=is_own_x)
                            hub.s.x(
                                "UPDATE messages SET state='queued', error=NULL, turn_id=NULL, "
                                "sterile=CASE WHEN ? THEN 1 ELSE sterile END WHERE id=?",
                                (1 if chk_x.get("sterile_egress") else 0, x["id"]),
                            )
                        out = hub._redact_msg_for(
                            hub.s.message(x["id"]), self.viewer,
                            viewer_verified=bool(self.viewer_verified),
                        )
                    return 200, out
                if path == "/api/agents":
                    b.pop("brief_meta", None)  # V6-S2-02: never accept untrusted caller brief provenance metadata
                    collar.check_egress(hub, self.viewer or b.get("from"), "create_agent",
                                        byte_len=len(str(b.get("prompt") or b.get("title") or "").encode("utf-8")))
                    if self.viewer and b.get("provider") == "shell":
                        raise PermissionError("a plain shell pane runs as the owner, so only the owner opens one")
                    return 200, hub.create_agent(b)
                if path == "/api/dispatch":
                    return 200, hub.dispatch(b)
                if path == "/api/sessions/resume":
                    return 200, hub.resume_session(b)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/collar/break-glass", path)  # owner-only: never in AGENT_ROUTES
                if m:
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("collar break-glass is strictly owner-only")
                    return 200, collar.break_glass(hub, m.group(1), b.get("reason") or "", actor="owner")
                m = re.fullmatch(r"/api/agents/([\w.-]+)/collar/release", path)  # owner/internal only: never in AGENT_ROUTES
                if m:
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("collar release is strictly owner-only")
                    return 200, collar.release_lock(
                        hub,
                        m.group(1),
                        exit_kind=b.get("exit_kind") or "TERMINAL_CLEAN",
                        receipt_sha256=b.get("receipt_sha256"),
                        terminal_receipt=b.get("terminal_receipt") or b.get("receipt"),
                        reason=b.get("reason") or "",
                    )
                m = re.fullmatch(r"/api/agents/([\w.-]+)/choose", path)  # owner only: answer an open CLI dialog under blind curtain
                if m:
                    aid = m.group(1)
                    if not hub.s.agent(aid):
                        raise LookupError(aid)
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "choose", to_target=aid)
                        collar.check_lock_action(hub, aid, "choose")
                        t = hub.t.term(aid)
                        ch = t.choices() if t else None
                        if not ch:
                            raise ValueError("the terminal no longer shows an open choice")
                        if b.get("index") is not None:
                            k = int(b["index"])
                            if not (0 <= k < len(ch["options"])):
                                raise ValueError("option index out of range")
                        else:
                            k = inbox._pick(str(b.get("option") or b.get("answer") or ""), ch["options"])
                            if k is None:
                                raise ValueError("not one of its options: " + " / ".join(ch["options"]))
                        if not t.choose(k):
                            raise ValueError("the terminal's selection would not move")
                        hub.ack(where="agent=? AND kind='waiting'", args=(aid,), actor=self.actor)
                        hub.s.event(aid, "system", f"owner chose {ch['options'][k]!r} under blind curtain: {ch['question'][:150]}")
                    return 200, {"ok": True, "chosen": ch["options"][k], "index": k}
                m = re.fullmatch(r"/api/agents/([\w.-]+)/recap/seen", path)  # the owner read what happened before the clear
                if m:
                    return 200, memory.recap_seen(hub.s, m.group(1), b.get("n") or 0)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/clear", path)
                if m:
                    collar.check_egress(hub, self.viewer, "agent_action", to_target=m.group(1))
                    if collar.is_locked(hub, m.group(1)):
                        raise PermissionError(collar.LOCK_REFUSAL)
                    return 200, hub.clear_chat(m.group(1))
                if path == "/api/notifications":
                    if self.viewer:
                        b["agent"] = self.viewer
                    collar.check_egress(hub, self.viewer or b.get("agent"), "notify",
                                        byte_len=len(str(b.get("text") or "").encode("utf-8")))
                    routed = inbox.route_notify(hub, b.get("agent"), b.get("text"), b.get("level") or "need",
                                                b.get("idem"), project=b.get("project") or None)
                    if routed:
                        return 200, routed
                    return 200, hub.notify(b.get("agent"), b.get("text"), "notify", b.get("level") or "need", b.get("idem"),
                                           project=b.get("project") or None, source=b.get("unit") or None,
                                           paths=[x for x in (b.get("paths") or []) if isinstance(x, str)][:4])
                if path == "/api/notifications/ack-all":
                    collar.check_egress(hub, self.actor, "notifications")
                    hub.ack(actor=self.actor)
                    return 200, hub.notifications()
                m = re.fullmatch(r"/api/notifications/([\w.-]+)/ack", path)
                if m:
                    collar.check_egress(hub, self.actor, "notifications")
                    hub.ack(m.group(1), actor=self.actor)
                    return 200, hub.notifications()
                if path == "/api/focus":
                    if not self.owner_at_keys or self.viewer_verified:
                        raise PermissionError("dashboard focus is strictly owner-only")
                    blen = len(json.dumps(b, default=str).encode("utf-8"))
                    with collar._COLLAR_LOCK:
                        collar.check_egress(hub, self.actor, "focus", byte_len=blen)
                        return 200, hub.set_focus(b.get("agent"), inbox=b.get("inbox") is True)
                if path == "/api/restart":
                    return 200, hub.restart()
                if path == "/api/notes":
                    return 200, hub.add_note(b)
                if path == "/api/fieldnotes":
                    frm = self.actor
                    collar.check_egress(hub, frm, "fieldnotes",
                                        byte_len=len(str(b.get("text") or "").encode("utf-8")))
                    pid = hub.context_scope(self.viewer if self.viewer_verified else None, b.get("project"))
                    if b.get("set_path"):
                        if not self.owner_at_keys or self.viewer_verified or self.viewer:
                            raise PermissionError("only the owner may change the fieldnotes destination path")
                        p = fieldnotes.set_fieldnote_path(hub, pid, b["set_path"], actor="owner")
                        return 200, {**fieldnotes.status(hub, pid), "path": p}
                    text = b.get("text")
                    if text is None or not str(text).strip():
                        raise ValueError("text is required")
                    p, _ = fieldnotes.fieldnote_path(hub, pid)
                    roots = fieldnotes.explicit_project_dirs(hub, pid)
                    res = fieldnotes.append_fieldnote(p, str(text), title=b.get("title"), allowed_roots=roots)
                    try:
                        shared.record_ethnographic_note(hub.s, pid, str(text), frm=frm)
                    except Exception:
                        pass
                    return 200, {**res, "project": pid}
                if path == "/api/quota/plan":
                    return 200, quota.GOVERNOR.plan(
                        hub,
                        tasks=b.get("tasks", 1),
                        provider=b.get("provider"),
                        providers=b.get("providers"),
                        max_per_account=b.get("max_per_account") or quota.DEFAULT_MAX_PER_ACCOUNT,
                        exclude=b.get("exclude"),
                        refresh=bool(b.get("refresh")),
                    )
                if path == "/api/quota/lease":
                    collar.check_egress(hub, self.viewer or b.get("from"), "quota",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    return 200, quota.GOVERNOR.lease(
                        hub,
                        provider=b.get("provider"),
                        providers=b.get("providers"),
                        count=b.get("count", 1),
                        max_per_account=b.get("max_per_account") or quota.DEFAULT_MAX_PER_ACCOUNT,
                        ttl_s=b.get("ttl_s") or quota.DEFAULT_LEASE_TTL_S,
                        exclude=b.get("exclude"),
                        holder=self.viewer or b.get("holder") or b.get("from") or "owner",
                    )
                if path == "/api/quota/release":
                    collar.check_egress(hub, self.viewer or b.get("from"), "quota")
                    return 200, quota.GOVERNOR.release(b.get("lease_id"))
                if path == "/api/quota/report-429":
                    collar.check_egress(hub, self.viewer or b.get("from"), "quota",
                                        byte_len=len(str(b.get("reason") or "").encode("utf-8")))
                    return 200, quota.GOVERNOR.report_429(
                        hub,
                        account=b.get("account"),
                        lease_id=b.get("lease_id"),
                        retry_after_s=b.get("retry_after_s"),
                        reset_at=b.get("reset_at"),
                        providers=b.get("providers"),
                        reason=b.get("reason") or "HTTP 429 RESOURCE_EXHAUSTED",
                    )
                if path == "/api/spawn":
                    actor = self.viewer or b.get("from") or "owner"
                    provider_ban.check_providers(
                        b.get("providers"), hub,
                        provider=b.get("provider"), model=b.get("model"), models=b.get("models"),
                        action="sb spawn",
                    )
                    collar.check_egress(
                        hub, actor, "spawn",
                        byte_len=len(str(b.get("task") or b.get("prompt") or b.get("title") or "").encode("utf-8")),
                    )
                    proj_s = b.get("project") or (hub.s.agent(actor) or {}).get("project")
                    if proj_s:
                        oofda.check_launch_gate(hub.s, proj_s, action="sb spawn", actor=actor)
                        oodpfa.check_launch_gate(hub.s, proj_s, action="sb spawn", actor=actor)
                    nlp_res = subagent_guard.gate_hub_spawn(
                        hub, proj_s, str(b.get("prompt") or b.get("task") or b.get("title") or ""),
                        role=str(b.get("role") or b.get("name") or "spawn"),
                        actor=actor,
                        is_owner=bool(self.owner_at_keys and not self.viewer),
                        provider=b.get("provider"),
                        blind=b.get("blind"),
                        timeout_s=b.get("timeout_s") or b.get("timeout"),
                        kind="spawn",
                    )
                    if not (self.owner_at_keys and not self.viewer):
                        b = dict(b)
                        b["timeout_s"] = nlp_res["capped_timeout_s"]
                    res = spawner.spawn_agent(hub, b, actor=actor)
                    if isinstance(res, dict):
                        res["nlp_route"] = nlp_res
                    return (200 if res.get("ok") else 429), res
                if path == "/api/sweeps":
                    actor = self.viewer or b.get("from") or "owner"
                    provider_ban.check_providers(
                        b.get("providers"), hub,
                        provider=b.get("provider"), model=b.get("model"), models=b.get("models"),
                        action="sb sweep",
                    )
                    collar.check_egress(hub, actor, "sweep", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    proj_sw = b.get("project") or (hub.s.agent(actor) or {}).get("project")
                    if proj_sw:
                        oofda.check_launch_gate(hub.s, proj_sw, action="sb sweep", actor=actor)
                        oodpfa.check_launch_gate(hub.s, proj_sw, action="sb sweep", actor=actor)
                    tasks_txt = " ".join(
                        str((t.get("prompt") if isinstance(t, dict) else t) or "")
                        for t in (b.get("tasks") or [])[:4]
                    )
                    nlp_res = subagent_guard.gate_hub_spawn(
                        hub, proj_sw, f"{b.get('name') or ''}\n{tasks_txt}".strip(),
                        role="sweep",
                        actor=actor,
                        is_owner=bool(self.owner_at_keys and not self.viewer),
                        provider=b.get("provider"),
                        timeout_s=b.get("timeout_s") or b.get("task_timeout_s"),
                        kind="sweep",
                    )
                    out_sw = getattr(hub, "sweeps", spawner.SWEEPS).start(hub, b, actor=actor)
                    if isinstance(out_sw, dict):
                        out_sw["nlp_route"] = nlp_res
                    return 200, out_sw
                m = re.fullmatch(r"/api/sweeps/([\w.-]+)/cancel", path)
                if m:
                    collar.check_egress(hub, self.viewer or b.get("from"), "sweep")
                    return 200, getattr(hub, "sweeps", spawner.SWEEPS).cancel(m.group(1))
                if path == "/api/collapse":  # owner / switchboard maintainers only
                    if any(k in b for k in ("enabled", "idle_minutes", "lead_idle_minutes", "pin", "unpin")):
                        collapse.set_config(hub.s, b)
                    if b.get("run"):
                        return 200, collapse.run_collapse(
                            hub, project=b.get("project") or None, dry_run=bool(b.get("dry_run")),
                            reason=b.get("reason") or "manual collapse",
                        )
                    return 200, collapse.status(hub, project=b.get("project") or None)
                if path == "/api/collapse/wake":
                    frm = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, frm, "collapse")
                    pid = hub.context_scope(frm, b.get("project")) if b.get("project") else None
                    aid = b.get("agent")
                    if aid and not pid:
                        ag = hub.s.agent(aid)
                        if ag:
                            pid = hub.context_scope(frm, ag["project"])
                    return 200, collapse.wake_project_lead(
                        hub, pid, agent_id=aid, providers=b.get("providers"),
                    )
                if path == "/api/collapse/stale":  # owner / switchboard maintainers only
                    if any(k in b for k in ("enabled", "stale_days")):
                        collapse.set_stale_config(hub.s, b)
                    if b.get("run", True):
                        days = float(b["days"]) if b.get("days") is not None else None
                        excl = b.get("exclude_projects") or None
                        return 200, collapse.collapse_stale_queues(
                            hub, days=days, project=b.get("project") or None,
                            exclude_projects=excl, dry_run=bool(b.get("dry_run")),
                            reason=b.get("reason") or None,
                        )
                    return 200, {"config": collapse.stale_config(hub.s)}
                m = re.fullmatch(r"/api/projects/([\w.-]+)/reads", path)  # owner only: not in barrier.AGENT_ROUTES
                if m:
                    return 200, hub.grant_reads(m.group(1), b.get("reads"), b.get("tell", True))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/outside", path)  # owner only: not in barrier.AGENT_ROUTES
                if m:
                    return 200, hub.set_outside(m.group(1), b.get("read"), b.get("write"), b.get("tell", True))
                if path == "/api/summon":
                    return 200, hub.summon(b)
                if path == "/api/memfiles/save":  # owner only: edit or delete an auto-memory file from the app
                    return 200, rewind.save_memfile(b.get("path"), b.get("text"))
                if path == "/api/memfiles/delete":
                    return 200, rewind.delete_memfile(b.get("path"))
                m = re.fullmatch(r"/api/memory/(\d+)/delete", path)  # owner only: an outline, and memory lines it alone backs
                if m:
                    return 200, rewind.delete_outline(hub, m.group(1))
                m = re.fullmatch(r"/api/memory/(\d+)", path)  # owner only: correct an outline by hand
                if m:
                    return 200, rewind.edit_outline(hub, m.group(1), b)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/edit", path)
                if m:  # owner only (not in barrier.AGENT_ROUTES): change one record of the agent's transcript
                    if collar.is_locked(hub, m.group(1)):
                        raise PermissionError(collar.LOCK_REFUSAL)
                    return 200, rewind.edit(hub, m.group(1), b)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/rewind/copies/delete", path)
                if m:
                    return 200, rewind.delete_copies(m.group(1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/rewind", path)
                if m:  # owner only (not in barrier.AGENT_ROUTES): cuts the session transcript, keeps a copy
                    if collar.is_locked(hub, m.group(1)):
                        raise PermissionError(collar.LOCK_REFUSAL)
                    return 200, rewind.rewind(hub, m.group(1), b)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/compact", path)
                if m:
                    collar.check_egress(hub, self.viewer, "compact")
                    a = hub.s.agent(m.group(1))
                    if not a:
                        raise LookupError(m.group(1))
                    if a["mode"] != "managed" or a["provider"] != "claude":
                        raise ValueError("compact works on Claude agents that are on the switchboard")
                    return 200, hub.send({"to": a["id"], "body": "/compact", "idem": b.get("idem")})
                if path == "/api/setup":
                    return 200, hub.save_setup(b)
                if path == "/api/setup/test":
                    a = b.get("account") or {}
                    if a.get("kind", "api") != "api":
                        return 200, {"ok": True, "detect": config.detect()}
                    if not a.get("api_key") and a.get("key_env"):
                        a["api_key"] = config.env_key(a["key_env"])
                    return 200, config.test_api(a)
                if path == "/api/attest":  # an agent states a claim and its evidence; the hub checks it (sb attest)
                    collar.check_egress(hub, self.viewer or b.get("from"), "attest",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    me = hub.s.agent(b.get("from") or "")
                    if not me or me.get("gone"):
                        raise ValueError("sb attest is run by an agent, inside its terminal")
                    return 200, claims.attest(hub, me, b)
                m = re.fullmatch(r"/api/ledger/([\w.-]+)/propose", path)
                if m:
                    scope = m.group(1)
                    caller_id = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, caller_id, "ledger_propose",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    actor = hub.s.agent(caller_id) if caller_id != "owner" else "owner"
                    if self.viewer:
                        me_ag = hub.s.agent(self.viewer)
                        if me_ag and not barrier.unlimited(me_ag["project"]) and scope not in (me_ag["project"], me_ag["id"]):
                            raise PermissionError(f"agent {me_ag['id']} may only propose to ledger scope {me_ag['project']!r}")
                    allow_assert = bool(b.get("allow_host_assert")) and self.owner_at_keys and not self.viewer
                    res = claims.verify_proposal(hub, scope, b, actor=actor or caller_id,
                                                 allow_host_assert=allow_assert)
                    if res.get("ok"):
                        hub.omni.emit_ledger_update(scope)
                    return 200, res
                m = re.fullmatch(r"/api/ledger/([\w.-]+)/revoke", path)  # owner-only: monotonic revoke
                if m:
                    scope = m.group(1)
                    tid = (b.get("entry_id") or b.get("id") or "").strip()
                    if not tid:
                        raise ValueError("entry_id is required")
                    rec = ledger.revoke_entry(scope, tid, reason=b.get("reason") or "",
                                              actor=self.viewer or b.get("from") or "owner")
                    hub.omni.emit_ledger_update(scope, entry=rec)
                    return 200, {"ok": True, "entry": rec, "chain": ledger.verify_chain(scope)}
                if path == "/api/branches":
                    caller_id = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, caller_id, "branch", byte_len=len(str(b.get("task") or "").encode("utf-8")))
                    me_ag = hub.s.agent(caller_id) if caller_id != "owner" else None
                    scope = (b.get("scope") or (me_ag["project"] if me_ag else None) or omni.GLOBAL_SCOPE).strip()
                    if self.viewer and me_ag and not barrier.unlimited(me_ag["project"]) and scope not in (me_ag["project"], me_ag["id"]):
                        raise PermissionError(f"agent {me_ag['id']} may only run branches in project {me_ag['project']!r}")
                    res = branches.run_branch_search(
                        hub,
                        scope,
                        b.get("task") or "",
                        stages=b.get("stages") or branches.DEFAULT_STAGES,
                        branch_cmd=b.get("branch_cmd"),
                        verify_cmd=b.get("verify_cmd"),
                        base_cwd=b.get("cwd") or (me_ag.get("cwd") if me_ag else None),
                        max_tokens=int(b.get("max_tokens") or 800),
                        commit_to_ledger=bool(b.get("commit", True)),
                        actor=caller_id,
                        tags=b.get("tags") or [],
                        timeout_s=int(b.get("timeout_s") or 60),
                        on_stage=lambda info: hub.omni.emit_branch_update(scope, info),
                    )
                    hub.omni.emit_branch_update(scope, {**res, "state": "done" if res.get("ok") else "failed"})
                    if (res.get("commit") or {}).get("ok"):
                        hub.omni.emit_ledger_update(scope)
                    return 200, res
                if path == "/api/trust/require":  # owner: tick or untick an agent's attest box
                    a = hub.s.agent(b.get("agent") or "")
                    if not a or a.get("gone"):
                        raise LookupError(b.get("agent"))
                    return 200, claims.set_required(hub.s, a, bool(b.get("on")))
                if path == "/api/nodes/default":  # owner: the account type every seat starts on
                    return 200, nodes.set_default_provider(hub, b.get("provider"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/standardize", path)  # owner: align 3-floor template
                if m:
                    return 200, nodes.standardize(hub, m.group(1), self.viewer or "owner")
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/provision", path)  # owner: provision 3-floor defaults
                if m:
                    return 200, nodes.provision_defaults(hub, m.group(1), self.viewer or "owner")
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/fold", path)  # owner: retire the agents outside the seats
                if m:
                    return 200, nodes.fold(hub, m.group(1), self.viewer or "owner")
                m = re.fullmatch(r"/api/projects/([\w.-]+)/marks", path)  # owner: pin lead/architect/illustrator
                if m:
                    return 200, nodes.set_mark(hub, m.group(1), b.get("role"), b.get("agent"), b.get("on", True))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/reserve", path)  # owner: keep an agent outside the seats
                if m:
                    return 200, nodes.set_reserve(hub, m.group(1), b.get("agent"), b.get("on", True))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/(\w+)", path)  # owner: a seat's model, provider, agent
                if m:
                    return 200, nodes.set_seat(hub, m.group(1), m.group(2), b)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/nodes/(\w+)/pickup", path)  # owner picks a seat back up
                if m:
                    return 200, nodes.pickup(hub, m.group(1), m.group(2), self.viewer or "owner")
                if path == "/api/airlock":  # strictly owner-only: never callable by any agent (incl. MAINTAINERS)
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("airlock policy overrides are strictly owner-only")
                    return 200, {"policy": airlock.set_settings(hub.s, b)}
                if path == "/api/airlock/escalate":
                    collar.check_egress(
                        hub, self.viewer or b.get("from") or "owner", "airlock_escalate",
                        byte_len=len(json.dumps(b, default=str).encode("utf-8")),
                    )
                    return 200, airlock.escalate_break(
                        hub, b,
                        actor=self.viewer or "owner",
                        is_owner=bool(self.owner_at_keys and not self.viewer),
                    )
                m = re.fullmatch(r"/api/airlock/breaks/([\w.-]+)/resolve", path)
                if m:
                    return 200, airlock.resolve_break(
                        hub, m.group(1), b,
                        actor=self.viewer or "owner",
                        is_owner=bool(self.owner_at_keys and not self.viewer),
                        viewer=self.viewer,
                        viewer_verified=bool(self.viewer_verified),
                    )
                if path == "/api/oofda/trigger":
                    actor = self.viewer or b.get("triggered_by") or b.get("from") or "owner"
                    collar.check_egress(hub, self.viewer or b.get("from") or "owner", "oofda",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    proj = b.get("project")
                    ag_id = self.viewer or b.get("agent") or ""
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            if proj and proj != me_o["project"]:
                                raise PermissionError(f"cannot trigger OOFDA on outside project {proj!r}")
                            proj = me_o["project"]
                        elif not proj and me_o:
                            proj = me_o["project"]
                    elif not proj and ag_id:
                        proj = (hub.s.agent(ag_id) or {}).get("project")
                    return 200, oofda.trigger(
                        hub.s, proj, agent=ag_id, triggered_by=actor,
                        source=b.get("source") or "api",
                        text=b.get("text") or "",
                        prompt_hash=b.get("prompt_hash") or "",
                        force_new=bool(b.get("force_new")),
                    )
                m = re.fullmatch(r"/api/oofda/([\w.-]+)/advance", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "oofda",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    pscope = None
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            pscope = me_o["project"]
                    return 200, oofda.advance(
                        hub.s, m.group(1), b.get("phase"),
                        summary=b.get("summary") or "",
                        actor=actor,
                        verdict=b.get("verdict") or "",
                        evidence=b.get("evidence") or {},
                        close=bool(b.get("close")),
                        project_scope=pscope,
                    )
                m = re.fullmatch(r"/api/oofda/([\w.-]+)/override", path)
                if m:
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("OOFDA override is strictly owner-only")
                    return 200, oofda.override_cycle(hub.s, m.group(1), b.get("reason") or "", actor="owner")
                if path == "/api/oofda/policy":
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("OOFDA project policy changes are strictly owner-only")
                    return 200, oofda.set_project_policy(
                        hub.s, b.get("project"), require_oofda=bool(b.get("require_oofda")), actor="owner",
                    )
                if path == "/api/oodpfa/trigger":
                    actor = self.viewer or b.get("triggered_by") or b.get("from") or "owner"
                    collar.check_egress(hub, self.viewer or b.get("from") or "owner", "oodpfa",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    proj = b.get("project")
                    ag_id = self.viewer or b.get("agent") or ""
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            if proj and proj != me_o["project"]:
                                raise PermissionError(f"cannot trigger OODPFA on outside project {proj!r}")
                            proj = me_o["project"]
                        elif not proj and me_o:
                            proj = me_o["project"]
                    elif not proj and ag_id:
                        proj = (hub.s.agent(ag_id) or {}).get("project")
                    return 200, oodpfa.trigger(
                        hub.s, proj, agent=ag_id, triggered_by=actor,
                        source=b.get("source") or "api",
                        text=b.get("text") or "",
                        prompt_hash=b.get("prompt_hash") or "",
                        force_new=bool(b.get("force_new")),
                    )
                m = re.fullmatch(r"/api/oodpfa/([\w.-]+)/advance", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "oodpfa",
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    pscope = None
                    if self.viewer:
                        me_o = hub.s.agent(self.viewer)
                        if me_o and not barrier.unlimited(me_o["project"]):
                            pscope = me_o["project"]
                    return 200, oodpfa.advance(
                        hub.s, m.group(1), b.get("phase"),
                        summary=b.get("summary") or "",
                        actor=actor,
                        verdict=b.get("verdict") or "",
                        evidence=b.get("evidence") or {},
                        close=bool(b.get("close")),
                        project_scope=pscope,
                    )
                m = re.fullmatch(r"/api/oodpfa/([\w.-]+)/override", path)
                if m:
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("OODPFA override is strictly owner-only")
                    return 200, oodpfa.override_cycle(hub.s, m.group(1), b.get("reason") or "", actor="owner")
                if path == "/api/oodpfa/policy":
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("OODPFA project policy changes are strictly owner-only")
                    return 200, oodpfa.set_project_policy(
                        hub.s, b.get("project"), require_oodpfa=bool(b.get("require_oodpfa")), actor="owner",
                    )
                if path == "/api/subagent-lock":
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("subagent-lock policy changes are strictly owner-only")
                    return 200, {"policy": subagent_guard.set_policy(hub.s, b, actor="owner")}
                if path == "/api/provider-ban":
                    if self.viewer or not self.owner_at_keys:
                        raise PermissionError("provider-ban policy changes are strictly owner-only")
                    return 200, {"policy": provider_ban.set_policy(hub.s, b, actor="owner")}
                if path == "/api/subagent-lock/classify":
                    actor = self.viewer or b.get("from") or "owner"
                    proj_cl = b.get("project") or (hub.s.agent(actor) or {}).get("project") or ""
                    pol = subagent_guard.get_policy(hub.s)
                    active_w = subagent_guard.active_worker_count(hub, proj_cl) if proj_cl else 0
                    return 200, nlp_router.classify_spawn(
                        str(b.get("prompt") or b.get("text") or ""),
                        role=str(b.get("role") or ""),
                        project=proj_cl,
                        provider=b.get("provider"),
                        blind=b.get("blind"),
                        timeout_s=b.get("timeout_s"),
                        active_workers=active_w,
                        max_active_workers=pol.get("max_active_workers", 4),
                        max_timeout_s=pol.get("max_timeout_s", 1800),
                        hub=hub,
                    )
                if path == "/api/settings":
                    if "airlock" in b:
                        if self.viewer or not self.owner_at_keys:
                            raise PermissionError("airlock policy overrides are strictly owner-only")
                        airlock.set_settings(hub.s, b["airlock"])
                    if "default_account" in b:
                        kinds = {x["name"]: x["kind"] for x in discovery.accounts()}
                        cur = hub.default_accounts()
                        for prov, name in (b["default_account"] or {}).items():
                            if kinds.get(name) != prov:
                                raise ValueError(f"{name} is not a {prov} account")
                            cur[prov] = name
                        hub.s.set_setting("default_account", cur)
                    if "handoff" in b:  # {enabled, at, reserve, parked}: automatic account moves
                        cfg = {**handoff.settings(hub.s), **{k: v for k, v in (b["handoff"] or {}).items()
                                                            if k in handoff.DEFAULTS}}
                        if not (50 <= int(cfg["at"]) <= 100) or not isinstance(cfg["reserve"], list) or not isinstance(cfg["parked"], list):
                            raise ValueError("handoff.at is 50..100; handoff.reserve and handoff.parked are lists of accounts")
                        hub.s.set_setting("handoff", cfg)
                    if "memory" in b:  # {enabled, model, daily_cap, idle_hours, versions}: project memory
                        memory.set_settings(hub.s, b["memory"])
                        if "daily_cap" in (b["memory"] or {}):
                            memory.requeue_capped(hub.s)
                    if "retention" in b:  # days and row counts, see switchboard/retention.py
                        retention.set_settings(hub.s, b["retention"])
                    if "claims" in b:  # claim verification / attest defaults (switchboard/claims.py)
                        cfg = {**claims.settings(hub.s), **{k: v for k, v in (b["claims"] or {}).items()
                                                            if k in claims.DEFAULTS}}
                        hub.s.set_setting("claims", cfg)
                    if "delivery" in b:  # mid-turn push delivery settings (switchboard/terminals.py)
                        cfg = {**terminals.delivery_settings(hub.s),
                               **{k: v for k, v in (b["delivery"] or {}).items() if k in terminals.DELIVERY_DEFAULTS}}
                        if not isinstance(cfg["push_only"], list) or not isinstance(cfg["push_off"], list):
                            raise ValueError("delivery.push_only and delivery.push_off must be lists of agent ids")
                        cfg["push"] = bool(cfg["push"])
                        hub.s.set_setting("delivery", cfg)
                    if "fleet_directive" in b:  # {id, text} or null: zero-wakeup one-time directive on each agent's next turn
                        shared.set_fleet_directive(hub.s, b["fleet_directive"])
                    return 200, {"default_account": hub.default_accounts(), "handoff": handoff.settings(hub.s),
                                 "memory": memory.settings(hub.s), "retention": retention.settings(hub.s),
                                 "claims": claims.settings(hub.s), "delivery": terminals.delivery_settings(hub.s),
                                 "fleet_directive": shared.fleet_directive(hub.s),
                                 "airlock": airlock.settings(hub.s)}
                if path == "/api/retention/run":  # owner only: not in barrier.AGENT_ROUTES
                    return 200, retention.sweep(hub)
                if path == "/api/open":  # owner at this machine only: open a web URL, folder or local file
                    if not self.owner_at_keys or self.viewer == "phone":
                        return 403, {"error": "desktop open is only available to the owner on the machine the hub runs on"}
                    aid = b.get("agent")
                    a = hub.s.agent(aid) if aid else None
                    proj_cwds = []
                    if a and a.get("project"):
                        p = hub.s.project(a["project"])
                        if p:
                            match = p.get("match") or {}
                            if isinstance(match, str):
                                try:
                                    match = json.loads(match) or {}
                                except ValueError:
                                    match = {}
                            cwds = match.get("cwd") or []
                            if isinstance(cwds, str):
                                cwds = [cwds]
                            proj_cwds.extend(d for d in cwds if isinstance(d, str) and d)
                        proj_cwds.append(os.path.join(config.workspace(), a["project"]))
                    return 200, open_desktop(b.get("target"), agent_cwd=(a or {}).get("cwd") or b.get("cwd"),
                                             project_cwd=proj_cwds or None, reveal=bool(b.get("reveal")))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/memory", path)  # owner only: correct it or take a rewrite back
                if m:
                    return 200, memory.set_text(hub, m.group(1), b.get("text"), b.get("restore"))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/divisions", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.upsert_division(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/entries", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.upsert_entry(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/entries/([\w.-]+)/(observe|promote|reject|shadow)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.act_entry(hub.s, pid, m.group(2), m.group(3), b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/nogoods", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.add_nogood(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/advisories", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.push_advisories(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/advisories/([\w.-]+)/(accept-for-review|defer)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league.decide_advisory(hub.s, pid, m.group(2), m.group(3), b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/tattles/dry-run", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, league.evaluate_owner_tattles(hub, pid, dry_run=True, ignore_opt_in=bool(b.get("ignore_opt_in")))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/tattles/([\w.-]+)/decide", path)
                if m:
                    if self.viewer:
                        raise PermissionError("owner-only league tattle alert can only be resolved by the owner")
                    return 200, league.decide_tattle(hub, m.group(1), m.group(2), b, by="owner")
                m = re.fullmatch(r"/api/projects/([\w.-]+)/blind-review/dry-run", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, blind_review.tick(hub, project=pid, dry_run=True, ignore_opt_in=bool(b.get("ignore_opt_in")))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/blind-review/config", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, blind_review.set_config(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/blind-review/([\w.-]+)/cancel", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, blind_review.cancel_trio(hub.s, pid, m.group(2), reason=str(b.get("reason") or "cancelled"), actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/dry-run", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, shape_radio.tick(hub, project=pid, dry_run=True, ignore_opt_in=bool(b.get("ignore_opt_in")))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/config", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, shape_radio.set_config(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/sleep", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, shape_radio.set_sleep_mode(hub, pid, b.get("action", ""), hours=b.get("hours"),
                                                           window=b.get("window"), tz=b.get("tz"), nightly=b.get("nightly"), actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/evidence", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, shape_radio.add_evidence_record(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/evidence/([\w.-]+)/update", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, shape_radio.update_evidence_record(hub.s, pid, m.group(2), b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/radio/nudges/([\w.-]+)/(ack|defer|resolve|retract)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, shape_radio.decide_nudge(
                        hub.s, pid, m.group(2), m.group(3), note=str(b.get("note") or ""),
                        later_outcome_ref=str(b.get("later_outcome_ref") or ""),
                        later_outcome=b.get("later_outcome") if isinstance(b.get("later_outcome"), dict) else None, actor=actor,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/sop/scope", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, sop_metrics.set_scope(hub.s, pid, b.get("division", ""), b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/sop/events", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, sop_metrics.append_event(
                        hub.s, pid, b.get("division", ""), b.get("kind", ""),
                        b.get("payload") if isinstance(b.get("payload"), dict) else b,
                        round_id=str(b.get("round_id") or ""), content_id=str(b.get("content_id") or ""),
                        observed_at=str(b.get("observed_at") or ""), actor=actor,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist/dry-run", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, obs_indist.submit_witness(
                        hub, pid, b.get("witness") if isinstance(b.get("witness"), dict) else b,
                        dry_run=True, actor=actor, ignore_opt_in=bool(b.get("ignore_opt_in")),
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist/submit", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, obs_indist.submit_witness(
                        hub, pid, b.get("witness") if isinstance(b.get("witness"), dict) else b,
                        dry_run=False, actor=actor,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist/config", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, obs_indist.set_config(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/obs-indist/([\w.-]+)/(resolve|withdraw)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, obs_indist.resolve_alert(
                        hub.s, pid, m.group(2), m.group(3),
                        separating_evidence_ref=str(b.get("separating_evidence_ref") or ""),
                        reason=str(b.get("reason") or ""), actor=actor,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/register", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, local_checks.register_check(hub, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/([\w.-]+)/dry-run", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, local_checks.dry_run_check(hub, pid, m.group(2))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/([\w.-]+)/run-once", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, local_checks.run_once_check(hub, pid, m.group(2), actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/local-checks/([\w.-]+)/(enable|disable|pause|resume|delete)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, local_checks.mutate_check(hub, pid, m.group(2), m.group(3), actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/views/validate", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, league_views.validate_request(hub.s, pid, b)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/views/register", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league_views.register_source(hub, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/league/views/([\w.-]+)/remove", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, league_views.remove_source(hub, pid, m.group(2), actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/records", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, gym.create_record(
                        hub.s, pid, kind=b.get("kind", ""), title=b.get("title", ""),
                        payload=b.get("payload") if isinstance(b.get("payload"), dict) else {},
                        actor=actor, cmd_id=b.get("cmd_id") or None, record_id=b.get("id") or None,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/records/([\w.-]+)/op", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    if b.get("expected_rev") is None:
                        raise ValueError("expected_rev is required on gym record operations")
                    return 200, gym.apply_op(
                        hub.s, pid, m.group(2), op=b.get("op", ""), expected_rev=int(b["expected_rev"]),
                        patch=b.get("patch") if isinstance(b.get("patch"), dict) else {},
                        actor=actor, cmd_id=b.get("cmd_id") or None,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/links", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, gym.add_link(
                        hub.s, pid, src_id=b.get("src_id", ""), src_kind=b.get("src_kind", "ref"),
                        rel=b.get("rel", ""), dst_id=b.get("dst_id", ""), dst_kind=b.get("dst_kind", "ref"),
                        meta=b.get("meta") if isinstance(b.get("meta"), dict) else {}, actor=actor,
                    )
                m = re.fullmatch(r"/api/projects/([\w.-]+)/gym/witnesses/independence", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, gym.count_independent_witnesses(hub.s, pid, list(b.get("witness_ids") or []))
                m = re.fullmatch(r"/api/projects/([\w.-]+)/profiles", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, launch_profiles.create_profile(hub.s, pid, b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/profiles/([\w.-]+)/preflight", path)
                if m:
                    pid = hub.context_scope(self.viewer, m.group(1), read=True)
                    return 200, launch_profiles.preflight_profile(hub.s, pid, m.group(2), b)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/axiom/verify", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    pid = hub.context_scope(self.viewer, m.group(1), read=False)
                    return 200, coprocessor_axiom.verify_and_issue(hub.s, pid, b, actor=actor)
                if path == "/api/helpers":
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "helpers",
                                        byte_len=len(str(b.get("task") or b.get("prompt") or "").encode("utf-8")))
                    proj_h = (hub.s.agent(actor) or {}).get("project")
                    if proj_h:
                        oofda.check_launch_gate(hub.s, proj_h, action="sb helper", actor=actor)
                        oodpfa.check_launch_gate(hub.s, proj_h, action="sb helper", actor=actor)
                    nlp_h = subagent_guard.gate_hub_spawn(
                        hub, proj_h, str(b.get("task") or b.get("prompt") or ""),
                        role="helper",
                        actor=actor,
                        is_owner=bool(self.owner_at_keys and not self.viewer),
                        timeout_s=int(b.get("minutes") or 10) * 60,
                        kind="helper",
                    )
                    res_h = helpers.start(hub, b)
                    if isinstance(res_h, dict):
                        res_h["nlp_route"] = nlp_h
                    return 200, res_h
                if path == "/api/phone/pair":  # a one-time code for the QR (from this computer only)
                    if b.get("origin"):
                        phone.set_origin(b["origin"])
                    if not phone.origin():
                        raise ValueError("set the phone address first (https://<your hostname>)")
                    token, ttl = phone.new_pairing()
                    return 200, {"url": f"{phone.origin()}/gate/#pair={token}", "expires_in": ttl, **phone.status()}
                if path == "/api/phone/unpair":
                    phone.unpair()
                    return 200, phone.status()
                m = re.fullmatch(r"/api/agents/([\w.-]+)/relaunch", path)
                if m:
                    collar.check_egress(hub, self.viewer, "agent_action", to_target=m.group(1),
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    collar.check_lock_action(hub, m.group(1), "relaunch")
                    return 200, hub.relaunch(m.group(1), b)
                m = re.fullmatch(r"/api/agents/([\w.-]+)/credits", path)  # owner-only: toggle extra usage credits
                if m:
                    return 200, hub.set_use_credits(m.group(1), bool(b.get("on")),
                                                    relaunch=b.get("relaunch", True), confirm=bool(b.get("confirm")))
                m = re.fullmatch(r"/api/accounts/([\w.-]+)/gather", path)  # owner: every agent of its type onto it
                if m:
                    return 200, hub.gather(m.group(1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)/(start|stop|account)", path)
                if m:
                    aid, act = m.groups()
                    collar.check_egress(hub, self.viewer, "agent_action", to_target=aid,
                                        byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    a = hub.s.agent(aid)
                    if not a:
                        raise LookupError(aid)
                    if act in ("stop", "account"):
                        collar.check_lock_action(hub, aid, act)
                    if act == "start":
                        provider_ban.check_provider(a["provider"], hub, model=a.get("model"), action=f"start {aid}")
                        hub.t.launch(a)
                    elif act == "stop":
                        if a["mode"] == "managed":
                            hub.r.stop(aid)
                        else:
                            hub.t.stop(aid, bool(b.get("confirm")))
                    else:
                        hub.switch_account(aid, b.get("account"), bool(b.get("confirm")))
                    return 200, hub.agent_view(hub.s.agent(aid), viewer=self.viewer,
                                               viewer_verified=bool(getattr(self, "viewer_verified", False)))
                if path == "/api/projects":
                    if not b.get("id"):
                        b["id"] = discovery.slug(b.get("name"))
                    new = not hub.s.project(b["id"])
                    kill.revive(hub, b["id"])
                    p = hub.s.upsert_project(b)
                    if new:  # a new project gets its own folder + 3-floor default template (PM Neon / Fat Middle Carbon / Basement Astra)
                        hub.ensure_project_dir(p["id"])
                        if b.get("provision_defaults", True):
                            try:
                                nodes.provision_defaults(hub, p["id"], by=self.actor or "owner")
                            except Exception:
                                pass
                        p = hub.s.project(p["id"])
                    return 200, p
                if path == "/api/decisions":
                    if self.viewer:
                        b["agent"] = self.viewer
                    collar.check_egress(hub, self.viewer or b.get("agent"), "ask",
                                        byte_len=len(str(b.get("question") or "").encode("utf-8")))
                    if not b.get("question"):
                        raise ValueError("question is required")
                    if b.get("agent") and b["agent"] != "owner" and not hub.s.agent(b["agent"]):
                        raise ValueError(f"unknown agent {b['agent']!r}: a request is filed under the asking agent's own name")
                    blocking = bool(b.get("blocking"))
                    pause_dispatch = bool(b.get("pause_dispatch"))
                    if pause_dispatch and not blocking:
                        raise ValueError("pause_dispatch requires blocking=true")
                    expires_at = None
                    if blocking:
                        timeout_s = inbox.DEFAULT_BLOCK_TIMEOUT_S if b.get("timeout") is None else float(b["timeout"])
                        if not (0 < timeout_s <= inbox.MAX_BLOCK_TIMEOUT_S):
                            raise ValueError(f"timeout must be between 1 and {inbox.MAX_BLOCK_TIMEOUT_S} seconds")
                        expires_at = iso_from_epoch(math.ceil(time.time() + timeout_s))
                    else:
                        routed = inbox.route_ask(hub, b.get("agent"), b["question"], b.get("options") or [],
                                                 project=b.get("project") or None)
                        if routed:
                            return 200, routed
                    did = new_id("d")
                    project = b.get("project")
                    if not project and b.get("agent") and hub.s.agent(b["agent"]):
                        project = hub.s.agent(b["agent"])["project"]
                    hub.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at,blocking,pause_dispatch,expires_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (did, project, b.get("agent"), b["question"], json.dumps(b.get("options") or []), now(),
                             int(blocking), int(pause_dispatch), expires_at))
                    opts = " / ".join(b.get("options") or [])
                    verb = "needs attestation" if blocking else "asks"
                    ptag = " [DISPATCH PAUSED]" if pause_dispatch else ""
                    hub.notify(b.get("agent"), f"{verb}{ptag}: {b['question']}" + (f" ({opts})" if opts else ""),
                               kind="decision", idem=f"decision:{did}", project=project)
                    return 200, hub.s.decision(did)
                m = re.fullmatch(r"/api/decisions/([\w.-]+)/answer", path)
                if m:
                    dec = hub.s.decision(m.group(1))
                    if dec and dec.get("blocking") and self.viewer:
                        raise PermissionError("human attestation can only be answered by the owner")
                    return 200, hub.answer(m.group(1), (b.get("answer") or "").strip(), by=self.viewer or "owner")
                m = re.fullmatch(r"/api/decisions/([\w.-]+)/cancel", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "decision", byte_len=len(str(b.get("reason") or "").encode("utf-8")))
                    return 200, inbox.cancel_decision(hub, m.group(1), by=actor, reason=b.get("reason"))
                if path == "/api/inbox/clear-notices":  # owner-only: quietly ack non-decision need notices
                    proj = (b.get("project") or "").strip() or None
                    return 200, inbox.clear_notices(hub, project=proj, by=self.viewer or "owner")
                m = re.fullmatch(r"/api/inbox/([\w.-]+)/adopt", path)  # file an item with no project under one
                if m:
                    return 200, hub.adopt(m.group(1), (b.get("project") or "").strip())
                m = re.fullmatch(r"/api/inbox/([\w.-]+)/done", path)  # cross one inbox item off (answer, ack or dismiss)
                if m:
                    actor = self.viewer or (b.get("from") or "owner")
                    collar.check_egress(hub, actor, "inbox", byte_len=len(str(b.get("answer") or "").encode("utf-8")))
                    dec = hub.s.decision(m.group(1))
                    if dec and dec.get("blocking") and self.viewer:
                        raise PermissionError("human attestation can only be resolved by the owner")
                    return 200, inbox.done(hub, m.group(1), (b.get("answer") or "").strip() or None,
                                           actor,
                                           quiet=bool(b.get("quiet")), cancel=bool(b.get("cancel")))
                if path == "/api/reply":  # observed agent answering a pane pointer: sb reply <turn> "text"
                    turn = b.get("turn")
                    rows = hub.s.q("SELECT * FROM messages WHERE turn_id=?", (turn,))
                    if not rows:
                        raise LookupError(turn)
                    reply_len = len(str(b.get("body") or "").encode("utf-8"))
                    if self.viewer:
                        hub.context_scope(self.viewer, aid=rows[0]["to_agent"])
                        collar.check_egress(hub, self.viewer, "reply", byte_len=reply_len)
                    collar.check_egress(hub, rows[0]["to_agent"], "reply", byte_len=reply_len)
                    hub.s.x("UPDATE messages SET reply=? WHERE turn_id=?", (b.get("body", "")[:20000], turn))
                    agent = hub.s.agent(rows[0]["to_agent"])
                    hub.r.route_replies(agent, rows, b.get("body", ""))
                    return 200, {"ok": True}
                raise LookupError(path)

            self._guard(route)

        def do_DELETE(self):
            path = urlparse(self.path).path

            def route():
                m = re.fullmatch(r"/api/work/(\d+)", path)
                if m:
                    collar.check_egress(hub, self.viewer, "work")
                    return 200, fleet.work_delete(hub, m.group(1), actor=self.viewer or "owner")
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/(\d+)", path)  # owner/maintainer only
                if m:
                    collar.check_egress(hub, self.actor, "queue")
                    return 200, queues.delete_item(hub.s, m.group(1), int(m.group(2)), actor=self.actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)", path)  # owner only: not in barrier.AGENT_ROUTES
                if m:
                    return 200, kill.kill_project(hub, m.group(1))
                m = re.fullmatch(r"/api/agents/([\w.-]+)", path)
                if not m or not hub.s.agent(m.group(1)):
                    raise LookupError(path)
                aid = m.group(1)
                collar.check_egress(hub, self.viewer, "agent", to_target=aid)
                if collar.is_locked(hub, aid):
                    raise PermissionError(collar.LOCK_REFUSAL)
                if hub.s.agent(aid).get("ghost"):  # nothing of it stays but its edits to files
                    return 200, ghost.close(hub, aid)
                if hub.t.running(aid):
                    hub.t.exit_cli(aid, interrupt=True)
                memory.session_ended(hub, hub.s.agent(aid), hub.s.agent(aid)["session_id"], "agent removed")
                hub.s.set_agent(aid, gone=1, state="stopped")
                hub.s.x("UPDATE projects SET lead=NULL WHERE lead=?", (aid,))
                return 200, {"ok": True}

            self._guard(route)

        def _terminal_ws(self, aid, start):
            a = hub.s.agent(aid)
            if a and collar.is_locked(hub, aid):
                return self._json(409, {"error": collar.LOCK_REFUSAL})
            if a and collar.is_redacted(hub, aid, None, verified=False):
                return self._json(409, {"error": "agent is blinded/collared; terminal stream redacted"})
            key = self.headers.get("Sec-WebSocket-Key")
            if not a or not key or "websocket" not in (self.headers.get("Upgrade") or "").lower():
                self.send_response(404 if not a else 400)
                self.end_headers()
                return
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", ws.accept_key(key))
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            sock = ws.WebSocket(self.rfile, self.wfile, self.connection)
            hub.terminal_session(sock, a, start)

        def do_PATCH(self):
            path = urlparse(self.path).path

            def route():
                b = self._body()
                m = re.fullmatch(r"/api/work/(\d+)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "work", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    return 200, fleet.work_update(hub, m.group(1), b)
                m = re.fullmatch(r"/api/projects/([\w.-]+)/queue/(\d+)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    collar.check_egress(hub, actor, "queue", byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                    return 200, queues.update_item(hub.s, m.group(1), int(m.group(2)), b, actor=actor)
                m = re.fullmatch(r"/api/projects/([\w.-]+)", path)
                if m:
                    actor = self.viewer or b.get("from") or "owner"
                    blen = len(json.dumps(b, default=str).encode("utf-8"))
                    # F04-PROJECT-WRITE-RACE: start store.tx() BEFORE check_egress inside _COLLAR_LOCK
                    # so egress check + tab_order + upsert_project sit inside one unified locked transaction.
                    with collar._COLLAR_LOCK:
                        try:
                            with hub.s.tx():
                                collar.check_egress(hub, actor, "project", to_target=m.group(1), byte_len=blen)
                                if not hub.s.project(m.group(1)):
                                    raise LookupError(m.group(1))
                                if "tab_order" in b:
                                    hub.set_tab_order(m.group(1), b["tab_order"])
                                allowed = {k: b[k] for k in ("name", "goal", "next_step", "status_note", "sources", "archived", "paused",
                                                             "pinned", "lead") if k in b}
                                if allowed.get("lead"):
                                    la = hub.s.agent(allowed["lead"])
                                    if not la or la["project"] != m.group(1):
                                        raise ValueError(f"{allowed['lead']} is not an agent on this project")
                                if "lead" in allowed and not allowed["lead"]:
                                    allowed["lead"] = ""
                                return 200, hub.s.upsert_project({"id": m.group(1), **allowed})
                        except PermissionError:
                            # Preserve audit record after tx rollback when check_egress denied the mutation.
                            if actor and actor not in ("owner", "system"):
                                col = collar.get_collar(hub, actor)
                                if col["mode"] in collar.SEALED_MODES or col["logic_only_lock"]:
                                    collar._log_blocked(hub.s, actor, m.group(1), "project", col["mode"], blen)
                            raise
                m = re.fullmatch(r"/api/agents/([\w.-]+)", path)
                if m:
                    aid = m.group(1)
                    if not hub.s.agent(aid):
                        raise LookupError(aid)
                    v_actor = self.viewer if self.viewer_verified else None
                    with collar._COLLAR_LOCK:
                        # D04: forbid sealed/locked agents from mutating shared agent metadata (title/model/effort/etc.)
                        # or toggling blind on another panel.
                        if v_actor:
                            if any(k in b for k in ("title", "account", "project", "model", "effort", "permission_mode", "paused")) \
                                    or ("blind" in b and aid != v_actor):
                                collar.check_egress(hub, v_actor, "agent", to_target=aid,
                                                    byte_len=len(json.dumps(b, default=str).encode("utf-8")))
                        if collar.is_locked(hub, aid) and any(
                            k in b for k in ("account", "project", "model", "effort", "permission_mode", "paused")
                        ):
                            raise PermissionError(collar.LOCK_REFUSAL)
                        if "collar" in b:
                            collar.set_collar(hub, aid, b["collar"], viewer=v_actor)
                        if "blind" in b:
                            hub.set_blind(aid, bool(b["blind"]), viewer=v_actor)
                        if "account" in b:
                            hub.switch_account(aid, b["account"])
                        upd = {}
                        if "project" in b:
                            hub.assign_project(aid, b["project"])
                        if "title" in b:
                            upd["title"] = b["title"]
                        if "paused" in b:
                            upd["paused"] = int(bool(b["paused"]))
                        for k in ("model", "effort", "permission_mode"):
                            if k in b:
                                upd[k] = b[k]
                        hub.s.set_agent(aid, **upd)
                    return 200, hub.agent_view(hub.s.agent(aid), viewer=self.viewer,
                                               viewer_verified=bool(self.viewer_verified))
                raise LookupError(path)

            self._guard(route)

        def _static(self, path):
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            full = os.path.realpath(os.path.join(WEB, rel))
            if not full.startswith(os.path.realpath(WEB) + os.sep) or not os.path.isfile(full):
                self.send_response(404)
                self.end_headers()
                return
            data = open(full, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(full)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return H


def main():
    hub = Hub()
    if os.environ.get("SB_SEED_TEST"):  # browser tests: fake CLIs (SB_CLAUDE_BIN, a "test" account), no discovery
        hub.sync_observed = lambda: None
        if not config.configured():  # a throwaway SB_CONFIG: one Claude account for the fake CLI
            config.set_accounts([{"name": "test", "kind": "claude"}])
            hub.ensure_router()
        if os.environ.get("FAKE_PROJECTS"):
            discovery.EXTRA_PROJECTS.append(os.environ["FAKE_PROJECTS"])
        for aid, pid in (("fake-1", "switchboard"), ("fake-2", "switchboard")):
            if not hub.s.agent(aid):
                hub.s.add_agent({"id": aid, "project": pid, "title": aid, "provider": "claude", "account": "test",
                                 "model": "claude-sonnet-5-5" if aid == "fake-1" else "claude-opus-5-5",
                                 "mode": "terminal", "cwd": ROOT, "state": "idle", "project_pinned": 1})
        hub.s.upsert_project({"id": "switchboard", "lead": "fake-1"})
    srv = hub.start(host="127.0.0.1", port=PORT)
    print(f"switchboard on http://127.0.0.1:{PORT}/", flush=True)
    try:
        srv.serve_forever()
    finally:
        hub.stop()


if __name__ == "__main__":
    main()
