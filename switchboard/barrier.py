"""The project barrier. An agent acts inside its own project; only the owner, by hand, acts across projects.
The one exception is the owner's own project, MAINTAINERS ("switchboard"): its agents act anywhere, as the owner does.

Two questions, answered here so hub.py asks them in one place:

1. What may an agent call? AGENT_ROUTES lists it. A route not listed is the owner's, so a route added later is closed
   until someone opens it on purpose.
2. Who is calling? Every agent runs as the owner's Unix user, so what a caller says about itself (the
   X-Switchboard-Agent header, SB_AGENT) proves nothing: `env -u SB_AGENT sb halt` claims to be nobody, which used to
   mean the owner. identify() looks past the claim at the process on the other end of the socket and its ancestors.

What this cannot stop: the same Unix user can write the HALT file itself, call systemctl, or start a process that looks
like the owner's terminal (`systemd-run --pty`). This barrier stops mistakes and casual workarounds; only a separate
Unix user for agents would make it a wall against an agent working hard to get through.
"""
import hmac
import os
import re
import secrets
import threading
from collections import namedtuple
from urllib.parse import urlparse

_ID = r"[\w.-]+"
_ROUTES = {
    "GET": rf"""/api/overview /api/whoami /api/fleet /api/vast /api/credits /api/work /api/work/\d+ /api/orphans /api/inbox /api/decisions/{_ID} /api/decisions/{_ID}/wait /api/jobs /api/jobs/[\w-]+ /api/helpers
        /api/chains /api/chains/\d+ /api/autopilot /api/autopilot/results
        /api/ledger/{_ID} /api/ledger/{_ID}/(?:render|verify|lessons|proposals)
        /api/branches /api/branches/{_ID}
        /api/context /api/projects/{_ID} /api/projects/{_ID}/context /api/memory
        /api/memory/\d+ /api/projects/{_ID}/memory /api/wiki /api/projects/{_ID}/(?:wiki|nodes|queue)
        /api/projects/{_ID}/queue/(?:next|\d+) /api/queue/lull /api/seal /api/seal/receipt /api/fieldnotes
        /api/projects/{_ID}/league /api/projects/{_ID}/league/nogoods /api/projects/{_ID}/league/birds
        /api/league/index /api/league/index/relate
        /api/projects/{_ID}/league/pending /api/projects/{_ID}/league/loop /api/projects/{_ID}/league/poker
        /api/projects/{_ID}/league/corridor /api/projects/{_ID}/league/pockets /api/projects/{_ID}/league/publish /api/projects/{_ID}/league/publish-check
        /api/projects/{_ID}/league/advisories /api/projects/{_ID}/league/advisories/{_ID}
        /api/projects/{_ID}/league/tattles /api/projects/{_ID}/league/index /api/projects/{_ID}/league/index/relate
        /api/projects/{_ID}/league/views /api/projects/{_ID}/league/views/{_ID}
        /api/projects/{_ID}/blind-review /api/projects/{_ID}/blind-review/{_ID}
        /api/projects/{_ID}/radio /api/projects/{_ID}/radio/(?:wakeup|evidence)
        /api/projects/{_ID}/sop /api/projects/{_ID}/sop/replay
        /api/projects/{_ID}/obs-indist /api/projects/{_ID}/obs-indist/wake-brief
        /api/projects/{_ID}/local-checks /api/projects/{_ID}/local-checks/{_ID}/(?:latest|runs)
        /api/projects/{_ID}/gym/records /api/projects/{_ID}/gym/records/{_ID}
        /api/projects/{_ID}/gym/links /api/projects/{_ID}/gym/events
        /api/projects/{_ID}/profiles /api/projects/{_ID}/profiles/{_ID}
        /api/axiom/status /api/axiom/schema /api/axiom/certs /api/axiom/certs/{_ID}
        /api/projects/{_ID}/axiom/status /api/projects/{_ID}/axiom/check /api/projects/{_ID}/axiom/certs/{_ID}
        /api/schedules /api/schedules/{_ID}
        /api/tokenrate /api/quota /api/accounts /api/sweeps /api/sweeps/{_ID} /api/collapse /api/collapse/stale /api/agents
        /api/airlock /api/airlock/breaks /api/airlock/breaks/{_ID}
        /api/oofda /api/oofda/{_ID}
        /api/oodpfa /api/oodpfa/{_ID}
        /api/subagent-lock
        /api/provider-ban
        /api/agents/{_ID} /api/agents/{_ID}/(?:context|chat|image|events|queue) /api/messages /api/messages/{_ID}
        /api/uploads/{_ID}""",
    "POST": rf"""/api/uploads /api/messages /api/messages/{_ID}/(?:cancel|retry) /api/work /api/fleet/probe /api/jobs
        /api/jobs/adopt /api/jobs/[\w-]+/stop /api/chains /api/chains/\d+/(?:pause|resume|cancel|retry) /api/chains/pools/{_ID}
        /api/ledger/{_ID}/propose /api/branches
        /api/airlock/escalate /api/airlock/breaks/{_ID}/resolve
        /api/oofda/trigger /api/oofda/{_ID}/advance
        /api/oodpfa/trigger /api/oodpfa/{_ID}/advance
        /api/subagent-lock/classify
        /api/projects/{_ID}/queue /api/projects/{_ID}/queue/claim /api/queue/lull
        /api/projects/{_ID}/queue/\d+/(?:start|heartbeat|done|fail|cancel|pause|resume|release|retry)
        /api/projects/{_ID}/league/(?:divisions|entries|nogoods|import|closeout|loop|corridor|pockets|ingest|publish-check|advisories)
        /api/projects/{_ID}/league/advisories/{_ID}/(?:accept-for-review|defer)
        /api/projects/{_ID}/league/tattles/dry-run
        /api/projects/{_ID}/league/views/(?:validate|register) /api/projects/{_ID}/league/views/{_ID}/remove
        /api/projects/{_ID}/blind-review/(?:dry-run|config) /api/projects/{_ID}/blind-review/{_ID}/cancel
        /api/projects/{_ID}/radio/(?:dry-run|config|sleep|evidence)
        /api/projects/{_ID}/radio/evidence/{_ID}/update
        /api/projects/{_ID}/radio/nudges/{_ID}/(?:ack|defer|resolve|retract)
        /api/projects/{_ID}/sop/(?:scope|events)
        /api/projects/{_ID}/obs-indist/(?:dry-run|submit|config)
        /api/projects/{_ID}/obs-indist/{_ID}/(?:resolve|withdraw)
        /api/projects/{_ID}/local-checks/register
        /api/projects/{_ID}/local-checks/{_ID}/(?:dry-run|run-once|enable|disable|pause|resume|delete)
        /api/projects/{_ID}/league/index/sync /api/projects/{_ID}/league/pockets/rebase
        /api/projects/{_ID}/league/pockets/{_ID}/(?:merge|falsify|activate)
        /api/projects/{_ID}/league/poker/(?:watch|unwatch|prune-watches|ack|reset|tick|noah)
        /api/projects/{_ID}/league/divisions/{_ID}/regime
        /api/projects/{_ID}/league/entries/{_ID}/(?:observe|promote|reject|shadow)
        /api/projects/{_ID}/league/birds/{_ID}/flea /api/projects/{_ID}/league/nogoods/{_ID}/retire
        /api/projects/{_ID}/gym/records /api/projects/{_ID}/gym/records/{_ID}/op
        /api/projects/{_ID}/gym/links /api/projects/{_ID}/gym/witnesses/independence
        /api/projects/{_ID}/profiles /api/projects/{_ID}/profiles/{_ID}/(?:retire|preflight)
        /api/projects/{_ID}/axiom/(?:verify|check) /api/projects/{_ID}/axiom/certs/{_ID}/revoke
        /api/schedules /api/schedules/{_ID}/(?:pause|resume|run)
        /api/agents /api/dispatch /api/notifications /api/notes /api/fieldnotes /api/quota/(?:plan|lease|release|report-429) /api/spawn /api/sweeps /api/sweeps/{_ID}/cancel /api/collapse/wake /api/summon
        /api/helpers /api/attest /api/decisions /api/decisions/{_ID}/cancel /api/inbox/{_ID}/done /api/reply
        /api/agents/{_ID}/(?:interrupt|clear|compact|relaunch|start|stop|account)""",
    "PATCH": rf"/api/work/\d+ /api/projects/{_ID} /api/projects/{_ID}/queue/\d+ /api/agents/{_ID}",
    "DELETE": rf"/api/work/\d+ /api/agents/{_ID} /api/schedules/{_ID}",
}
AGENT_ROUTES = {m: [re.compile(r) for r in rs.split()] for m, rs in _ROUTES.items()}
# Routes strictly reserved for the human owner (never callable by any agent, including MAINTAINERS).
_OWNER_ONLY_NEVER_AGENT = {
    "GET": [
        re.compile(r"/api/notifications"),
    ],
    "POST": [
        re.compile(r"/api/airlock"),
        re.compile(r"/api/oofda/policy"),
        re.compile(rf"/api/oofda/{_ID}/override"),
        re.compile(r"/api/oodpfa/policy"),
        re.compile(rf"/api/oodpfa/{_ID}/override"),
        re.compile(r"/api/subagent-lock"),
        re.compile(r"/api/provider-ban"),
        re.compile(rf"/api/accounts/{_ID}/restore"),
        re.compile(rf"/api/agents/{_ID}/collar/break-glass"),
        re.compile(rf"/api/agents/{_ID}/collar/release"),
        re.compile(r"/api/focus"),
        re.compile(r"/api/notifications/ack-all"),
        re.compile(rf"/api/notifications/{_ID}/ack"),
        re.compile(rf"/api/projects/{_ID}/league/tattles/{_ID}/decide"),
    ],
    "DELETE": [
        re.compile(rf"/api/accounts/{_ID}"),
    ],
}
# Explicit allowlist for anonymous / unverified GET reads (non-owner, non-verified peer processes).
ANONYMOUS_READ_ROUTES = {
    "GET": [re.compile(r) for r in (
        r"/api/whoami",
        r"/api/seal",
        r"/api/seal/receipt",
        r"/api/omni/health",
        r"/api/axiom/status",
        r"/api/axiom/schema",
        rf"/api/projects/{_ID}/axiom/status",
        rf"/api/projects/{_ID}/axiom/check",
    )],
}
# The owner's own project: Switchboard's agents are the owner's terminal on the whole
# Switchboard. They are not limited like the others: every route, every project's agents, jobs and context.
MAINTAINERS = "switchboard"


def unlimited(project):
    return project == MAINTAINERS

BROWSERS = {"electron", "chrome", "chromium", "firefox", "firefox-bin", "brave", "msedge"}
AGENT_CLIS = {"claude", "codex", "gemini", "hermes", "antigravity", "agy", "atlas-ingine"}
OWNER_PROGRAMS = ("switchboard.gate",)  # the paired phone's gate


def agent_may(method, path, project=None):
    if any(r.fullmatch(path) for r in _OWNER_ONLY_NEVER_AGENT.get(method, ())):
        return False
    if unlimited(project):
        return True
    return any(r.fullmatch(path) for r in AGENT_ROUTES.get(method, ()))


def anonymous_may(method, path):
    """True iff an unauthenticated, non-owner-surface caller may call `method path`."""
    return any(r.fullmatch(path) for r in ANONYMOUS_READ_ROUTES.get(method, ()))


def refusal(path):
    """Written for an agent that just got refused: what it may do instead, and for the owner: where to type it."""
    if path.startswith("/api/fleet/"):
        hint = ("To read the HALT state use `sb fleet`. To stop your own job use `sb stop <id>`. If the whole fleet really "
                "should stop, `sb notify` the owner. ")
    else:
        hint = ""
    return (f"{path} acts across projects, so only the owner can do it and no agent may. {hint}"
            "Owner: use the dashboard, a Switchboard shell pane or your own terminal; a `!` line inside an agent's "
            "session counts as that agent.")


# ---------- who is on the other end of this socket ----------
Caller = namedtuple("Caller", "pid agent unmanaged owner_surface verified ancestry_complete", defaults=(False, False))
NOBODY = Caller(None, None, False, False, False, False)


OWNER_TOKEN_HEADER = "X-Switchboard-Owner-Token"
OWNER_COOKIE = "sb_owner"


def owner_token_path(state_dir=None):
    root = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
    return os.path.join(root, "owner.token")


def ensure_owner_token(state_dir):
    """Create (mode 0600) or load the per-state-dir cryptographic owner authentication secret."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    path = owner_token_path(state_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        if len(tok) >= 32 and not any(c.isspace() for c in tok):
            os.chmod(path, 0o600)
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(32)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return tok


def read_owner_token(state_dir=None):
    """Read the per-state-dir owner token if present and readable, else None."""
    try:
        with open(owner_token_path(state_dir), "r", encoding="utf-8") as f:
            tok = f.read().strip()
        return tok if len(tok) >= 32 and not any(c.isspace() for c in tok) else None
    except OSError:
        return None


def verify_owner_token(provided, expected):
    """Constant-time verification of a caller-supplied owner token against the hub's secret."""
    if not isinstance(provided, str) or not isinstance(expected, str) or not provided or not expected:
        return False
    try:
        a = provided.strip().encode("utf-8")
        b = expected.strip().encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(a, b)


def _inode(client_port, server_port):
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as f:
                next(f, None)
                for line in f:
                    p = line.split()
                    if int(p[1].rsplit(":", 1)[1], 16) == client_port and int(p[2].rsplit(":", 1)[1], 16) == server_port:
                        return p[9]
        except (OSError, ValueError, IndexError):
            continue
    return None


def _socket_uid(client_port, server_port):
    """Kernel socket owner UID from /proc/net/tcp{,6} (column 7), or None."""
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as f:
                next(f, None)
                for line in f:
                    p = line.split()
                    if int(p[1].rsplit(":", 1)[1], 16) == client_port and int(p[2].rsplit(":", 1)[1], 16) == server_port:
                        return int(p[7])
        except (OSError, ValueError, IndexError):
            continue
    return None


def _proc_start_time(pid, proc="/proc"):
    """Linux /proc/<pid>/stat field 22 (starttime in clock ticks since boot), or None."""
    try:
        p = int(pid)
        if p <= 0:
            return None
        with open(f"{proc}/{p}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        if ")" not in stat:
            return None
        rest = stat.rsplit(")", 1)[1].split()
        return int(rest[19])
    except (OSError, ValueError, TypeError, IndexError):
        return None


_RECENT_LOCK = threading.Lock()
_RECENT_HOLDER_PIDS = []  # newest-hit verified client PIDs (avoids scanning large-FD daemons on every hub request)
_RECENT_HOLDER_MAX = 24


def _pid_holds_socket(pid, want):
    try:
        with os.scandir(f"/proc/{pid}/fd") as fds:
            for fd in fds:
                try:
                    if os.readlink(fd.path) == want:
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _holder(inode):
    """The process holding a socket. Checks recent verified client PIDs first, then newest-first /proc scan."""
    want = f"socket:[{inode}]"
    with _RECENT_LOCK:
        recent = list(_RECENT_HOLDER_PIDS)
    seen = set()
    for pid in recent:
        seen.add(pid)
        if _pid_holds_socket(pid, want):
            return pid
    for pid in sorted((int(d) for d in os.listdir("/proc") if d.isdigit()), reverse=True):
        if pid in seen:
            continue
        if _pid_holds_socket(pid, want):
            with _RECENT_LOCK:
                if pid in _RECENT_HOLDER_PIDS:
                    _RECENT_HOLDER_PIDS.remove(pid)
                _RECENT_HOLDER_PIDS.insert(0, pid)
                del _RECENT_HOLDER_PIDS[_RECENT_HOLDER_MAX:]
            return pid
    return None


def _read(pid, name):
    try:
        with open(f"/proc/{pid}/{name}", "rb") as f:
            return f.read()
    except OSError:
        return b""


def _proc(pid):
    stat = _read(pid, "stat").decode("utf-8", "replace")
    if ")" not in stat:
        return None
    rest = stat.rsplit(")", 1)[1].split()  # state ppid pgrp session tty_nr ... starttime(19)
    env = dict(kv.split("=", 1) for kv in _read(pid, "environ").decode("utf-8", "replace").split("\0") if "=" in kv)
    argv = _read(pid, "cmdline").decode("utf-8", "replace").split("\0")
    try:
        uid = os.stat(f"/proc/{int(pid)}").st_uid
    except OSError:
        uid = None
    start_time = int(rest[19]) if len(rest) > 19 else None
    return {"pid": pid, "ppid": int(rest[1]), "tty": int(rest[4]), "comm": stat[stat.index("(") + 1:stat.rindex(")")],
            "start_time": start_time, "uid": uid, "env": env, "argv": [a for a in argv if a]}


def _ours(env, server_port):
    """Does this process belong to this hub? Without this, a test hub run by an agent of the live hub would take its
    test client for that agent."""
    hub = env.get("SB_HUB")
    return not hub or urlparse(hub).port == server_port


def _is_cli(proc):
    names = {proc["comm"]} | {os.path.basename(a) for a in proc["argv"][:2]}
    return bool(names & AGENT_CLIS)


def _cgroup_is_agents(pid, hub_pid):
    """A process that detached from its parent (setsid, nohup, double fork) stays in the cgroup it started in. Those of
    the hub's cgroup are its agents' terminals; those of an sb-job unit are an agent's job."""
    mine, own = _read(pid, "cgroup"), _read(hub_pid, "cgroup")
    return b"sb-job-" in mine or (b".service" in mine and mine == own)


def identify(client_port, server_port, hub_pid=None, *, hub_agent_pids=None,
             owner_token_valid=False, hub_uid=None, hub_start_time=None):
    """Who holds the client end of this connection.

    Caller.verified is True ONLY when an ancestor PID matches a hub-recorded live agent process in
    `hub_agent_pids` (`{pid: (agent_id, start_time_ticks)}`) AND the live `/proc/<pid>/stat` start_time
    matches the recorded launch generation (prevents PID-reuse spoofing).
    An unmatched process setting `SB_AGENT` in its own environment is still restricted as `Caller.agent`
    (never granted `owner_surface`), with `Caller.verified=False`.
    Caller.unmanaged is an agent CLI or an agent's detached child with no agent id to show for it.
    Caller.owner_surface is True ONLY when the caller presented a valid per-hub owner token
    (`owner_token_valid=True`), has kernel peer UID equal to the hub UID, AND has ZERO recorded-agent,
    SB_AGENT, agent-CLI, or agent-cgroup ancestry. Process-controlled names (`comm`/`argv`), TTY presence,
    and hub ancestry NEVER grant owner authority.
    """
    hub_pid = hub_pid or os.getpid()
    hub_uid = os.getuid() if hub_uid is None else int(hub_uid)
    hub_st = hub_start_time if hub_start_time is not None else _proc_start_time(hub_pid)
    inode = _inode(client_port, server_port)
    sock_uid = _socket_uid(client_port, server_port) if inode else None
    pid = _holder(inode) if inode else None
    if not pid:
        return NOBODY
    if pid == hub_pid:  # the hub's own process: still requires valid owner token + verified start_time/UID match
        live_st = _proc_start_time(pid)
        if hub_st is None or live_st is None or int(live_st) != int(hub_st):
            return NOBODY
        uid_ok = (sock_uid is not None and int(sock_uid) == hub_uid)
        return Caller(pid, None, False, bool(owner_token_valid and uid_ok), False, True)
    recorded_map = hub_agent_pids or {}
    recorded_agent, agent, unmanaged, reached_hub, in_pane = None, None, False, False, False
    ancestry_complete = False
    first, cur, seen = None, pid, set()
    while cur and cur > 1 and cur not in seen:
        seen.add(cur)
        if cur == hub_pid:
            cur_st = _proc_start_time(cur)
            if hub_st is not None and cur_st is not None and int(cur_st) == int(hub_st):
                reached_hub = True
                ancestry_complete = True
            else:
                ancestry_complete = False
            break
        proc = _proc(cur)
        if not proc:
            ancestry_complete = False
            break
        first = first or proc
        if recorded_agent is None and cur in recorded_map:
            rec = recorded_map[cur]
            if isinstance(rec, (tuple, list)) and len(rec) == 2:
                ra, rec_st = rec
                proc_st = proc.get("start_time")
                if (ra and ra not in ("owner", "system")
                        and rec_st is not None and proc_st is not None
                        and int(proc_st) == int(rec_st)):
                    recorded_agent = ra
        if _ours(proc["env"], server_port):
            who = proc["env"].get("SB_AGENT")
            if agent is None and who and who != "owner":
                agent = who
        if _is_cli(proc):
            unmanaged = True
        joined = " ".join(proc["argv"][:4])
        if "switchboard.ptyholder" in joined:
            in_pane = True
        cur = proc["ppid"]
    if not ancestry_complete and cur == 1 and first is not None:
        ancestry_complete = True
    if recorded_agent:
        return Caller(pid, recorded_agent, False, False, True, bool(ancestry_complete))
    if not first:
        return NOBODY
    if agent:
        return Caller(pid, agent, False, False, False, bool(ancestry_complete))
    if not reached_hub and not in_pane and _ours(first["env"], server_port) and _cgroup_is_agents(pid, hub_pid):
        unmanaged = True
    if unmanaged:
        return Caller(pid, None, True, False, False, bool(ancestry_complete))
    uid_ok = (sock_uid is not None and int(sock_uid) == hub_uid)
    return Caller(pid, None, False, bool(owner_token_valid and uid_ok and ancestry_complete), False, bool(ancestry_complete))


# ---------- what an agent sees of the shared fleet ----------
_HOST_FIELDS = ("name", "ssh", "desktop", "order", "reserve", "labels", "reachable", "error", "probed_at", "age_s",
                "probe_ms", "hostname", "wsl", "user_manager", "uptime_s", "capacity", "desktop_metrics", "errors")


def fleet_for(view, project, agent_ids):
    """The fleet as one project may see it: every host's capacity (it has to place work), but only its own jobs."""
    hosts = []
    for h in view.get("hosts", []):
        tracked = [j for j in h.get("tracked") or [] if j.get("project") == project]
        untracked = [u for u in h.get("untracked") or [] if u.get("agent") in agent_ids]
        units = {j.get("unit") for j in tracked}
        hosts.append({**{k: h[k] for k in _HOST_FIELDS if k in h}, "tracked": tracked, "untracked": untracked,
                      "jobs": [j for j in h.get("jobs") or [] if j.get("unit") in units]})  # a list, as the owner's view has
    placers = dict(view.get("placers") or {})
    if placers.get("workboard"):
        wb = dict(placers["workboard"])
        wb["jobs"] = [j if j.get("project") == project else
                      {"id": j.get("id"), "status": j.get("status"), "lane": j.get("lane"), "host": j.get("host"),
                       "project": "(another project)"} for j in wb.get("jobs") or []]
        wb["preempted"] = [j for j in wb.get("preempted") or [] if j.get("project") == project]
        placers["workboard"] = wb
    config = {k: v for k, v in (view.get("config") or {}).items() if k in ("exists", "jobs", "budgets", "path")}
    queued = [j for j in view.get("queued") or [] if j.get("project") == project]
    return {**view, "hosts": hosts, "queued": queued, "placers": placers, "config": config}
