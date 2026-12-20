"""Durable Switchboard job chaining, standing soak backfill, and fleet pool keeper.

Keeps local GPU/CPU pools continuously fed without relying on an LLM to babysit long-running jobs:
  - Priority queues per pool (configured via `sb chain pool` or `SB_CHAIN_POOLS`).
  - Sequential/DAG chaining (--after <chain_id> or --after-job <job_id>).
  - Standing repeating soak backfill (--soak [--max-runs N]): automatically re-queues on exit 0 and on
    gpu-workboard preemption so long soak jobs never get dropped when a higher-priority job borrows a card.
  - Proactive Switchboard messaging (sb send via hub.s.enqueue) on start, chain-completion, retry, failure,
    LOW_QUEUE_ALERT (queued < min_queue), and IDLE_POOL_ALERT (clean idle cards with nothing queued).
  - Strictly respects sb halt, gpu-workboard leases, and any parked GPU labels in SB_CHAIN_PARKED_LABELS.
"""
import json
import os
import re
import time

from . import branches, collar, hosts, jobs
from .store import epoch, iso_from_epoch, now

POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
PARKED_LABELS = frozenset(x.strip() for x in os.environ.get("SB_CHAIN_PARKED_LABELS", "").split(",") if x.strip())
RETRY_BACKOFF_S = 60
SOAK_PRIORITY = 90
DEFAULT_PRIORITY = 50
DEFAULT_POOLS = ()

SCHEMA = """
CREATE TABLE IF NOT EXISTS chain_pools (
  name TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  gpu_required INTEGER DEFAULT 1,
  min_queue INTEGER DEFAULT 3,
  alert_cooldown_s INTEGER DEFAULT 900,
  notify_agents TEXT DEFAULT '[]',
  paused INTEGER DEFAULT 0,
  last_alert_at TEXT,
  last_alert_reason TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS chain_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pool TEXT NOT NULL,
  name TEXT NOT NULL,
  project TEXT,
  agent TEXT,
  cwd TEXT,
  argv TEXT NOT NULL,
  threads INTEGER DEFAULT 4,
  mem_mib INTEGER DEFAULT 16384,
  gpu_mib INTEGER,
  gpu_uuid TEXT,
  hours REAL DEFAULT 6.0,
  lane TEXT DEFAULT 'batch',
  priority INTEGER DEFAULT 50,
  after_id INTEGER,
  after_job TEXT,
  soak INTEGER DEFAULT 0,
  max_runs INTEGER,
  runs_done INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 5,
  attempts INTEGER DEFAULT 0,
  retry_after TEXT,
  notify TEXT DEFAULT '[]',
  state TEXT DEFAULT 'queued',
  job_id TEXT,
  last_error TEXT,
  created_at TEXT,
  started_at TEXT,
  finished_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS chain_tasks_pool_state ON chain_tasks(pool, state, priority, id);
CREATE INDEX IF NOT EXISTS chain_tasks_job ON chain_tasks(job_id);
"""


def init(store):
    """Ensure chain tables exist and seed default fleet pools idempotently."""
    with store.lock:
        if getattr(store, "_chains_inited", False):
            return
        if store.db.in_transaction:
            # executescript() implicitly commits any open sqlite3 transaction; run DDL statements directly instead.
            for stmt in SCHEMA.split(";"):
                s = stmt.strip()
                if s:
                    store.db.execute(s)
        else:
            store.db.executescript(SCHEMA)
        ts = now()
        for p in DEFAULT_POOLS:
            store.x(
                "INSERT OR IGNORE INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,"
                "paused,updated_at) VALUES(?,?,?,?,?,?,0,?)",
                (p["name"], p["host"], p["gpu_required"], p["min_queue"], p["alert_cooldown_s"],
                 json.dumps(p["notify_agents"]), ts),
            )
        store._chains_inited = True


def _jlist(raw):
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        vals = json.loads(raw or "[]")
        return [str(x).strip() for x in vals if str(x).strip()] if isinstance(vals, list) else []
    except ValueError:
        return []


def _pool_view(r):
    return {
        "name": r["name"],
        "host": r["host"],
        "gpu_required": bool(r["gpu_required"]),
        "min_queue": int(r["min_queue"] or 0),
        "alert_cooldown_s": int(r["alert_cooldown_s"] or 900),
        "notify_agents": _jlist(r["notify_agents"]),
        "paused": bool(r["paused"]),
        "last_alert_at": r["last_alert_at"],
        "last_alert_reason": r["last_alert_reason"],
        "updated_at": r["updated_at"],
    }


def _task_view(r):
    return {
        "id": r["id"],
        "pool": r["pool"],
        "name": r["name"],
        "project": r["project"],
        "agent": r["agent"],
        "cwd": r["cwd"],
        "argv": json.loads(r["argv"] or "[]"),
        "threads": r["threads"],
        "mem_mib": r["mem_mib"],
        "gpu_mib": r["gpu_mib"],
        "gpu_uuid": r["gpu_uuid"],
        "hours": r["hours"],
        "lane": r["lane"],
        "priority": r["priority"],
        "after_id": r["after_id"],
        "after_job": r["after_job"],
        "soak": bool(r["soak"]),
        "max_runs": r["max_runs"],
        "runs_done": int(r["runs_done"] or 0),
        "max_attempts": int(r["max_attempts"] or 5),
        "attempts": int(r["attempts"] or 0),
        "retry_after": r["retry_after"],
        "notify": _jlist(r["notify"]),
        "state": r["state"],
        "job_id": r["job_id"],
        "last_error": r["last_error"],
        "created_at": r["created_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "updated_at": r["updated_at"],
    }


def _send_agents(hub, targets, body, idem_prefix):
    """Deliver a concise Switchboard status/alert message to each live target agent."""
    sent = []
    seen = set()
    for aid in targets or ():
        aid = (aid or "").strip()
        if not aid or aid in seen or aid in ("owner", "system"):
            continue
        seen.add(aid)
        ag = hub.s.agent(aid)
        if not ag or ag.get("gone") or ag.get("paused") or ag.get("provider") == "shell":
            continue
        if hasattr(hub, "agent_exhausted") and hub.agent_exhausted(ag):
            continue
        try:
            hub.s.enqueue(aid, body, frm="system", idem=f"{idem_prefix}:{aid}")
            sent.append(aid)
        except Exception:
            pass
    return sent


def _recipients(hub, task, pool_row):
    """Agents to notify on task lifecycle transitions: task.notify + task.agent + pool.notify_agents."""
    out = list(_jlist(task.get("notify")))
    if task.get("agent") and task["agent"] not in out:
        out.append(task["agent"])
    if pool_row:
        for a in _jlist(pool_row.get("notify_agents")):
            if a not in out:
                out.append(a)
    return out


# ---------- CRUD ----------
def upsert_pool(hub, name, upd, *, actor=None):
    """Create or update a pool's host, min_queue, alert_cooldown_s, notify_agents, or paused flag."""
    act = actor if actor is not None else ((upd or {}).get("from") or (upd or {}).get("agent"))
    blen = len(json.dumps(upd or {}, default=str).encode("utf-8"))
    collar.check_egress(hub, act, "chain", byte_len=blen)
    init(hub.s)
    name = (name or "").strip()
    if not POOL_RE.match(name):
        raise ValueError("pool name: letters, digits, . _ - up to 40 chars")
    cur = hub.s.one("SELECT * FROM chain_pools WHERE name=?", (name,))
    host = (upd.get("host") or (cur["host"] if cur else None) or "").strip()
    if not host:
        raise ValueError(f"pool {name!r} does not exist yet; pass --host")
    hosts.host(hosts.load_config(), host)  # raises LookupError if unknown host
    gpu_req = int(bool(upd["gpu_required"])) if "gpu_required" in upd and upd["gpu_required"] is not None \
        else (int(cur["gpu_required"]) if cur else 1)
    min_q = max(0, int(upd["min_queue"])) if "min_queue" in upd and upd["min_queue"] is not None \
        else (int(cur["min_queue"]) if cur else 3)
    cool = max(60, int(upd["alert_cooldown_s"])) if "alert_cooldown_s" in upd and upd["alert_cooldown_s"] is not None \
        else (int(cur["alert_cooldown_s"]) if cur else 900)
    if "notify_agents" in upd and upd["notify_agents"] is not None:
        raw_n = upd["notify_agents"]
        notify = [x.strip() for x in (raw_n.split(",") if isinstance(raw_n, str) else raw_n) if str(x).strip()]
    else:
        notify = _jlist(cur["notify_agents"]) if cur else []
    paused = int(bool(upd["paused"])) if "paused" in upd and upd["paused"] is not None \
        else (int(cur["paused"]) if cur else 0)
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, act, "chain", byte_len=blen)
        ts = now()
        with hub.s.tx():
            hub.s.x(
                """INSERT INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,paused,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET host=excluded.host, gpu_required=excluded.gpu_required,
                   min_queue=excluded.min_queue, alert_cooldown_s=excluded.alert_cooldown_s,
                   notify_agents=excluded.notify_agents, paused=excluded.paused, updated_at=excluded.updated_at""",
                (name, host, gpu_req, min_q, cool, json.dumps(notify), paused, ts),
            )
    return _pool_view(hub.s.one("SELECT * FROM chain_pools WHERE name=?", (name,)))


def add(hub, b):
    """Enqueue a chained or standing soak task onto a pool and try to dispatch right away."""
    collar.check_egress(
        hub, b.get("agent") or b.get("from"), "chain",
        byte_len=len(json.dumps(b, default=str).encode("utf-8")),
    )
    init(hub.s)
    pool_name = (b.get("pool") or "default").strip()
    pool = hub.s.one("SELECT * FROM chain_pools WHERE name=?", (pool_name,))
    if not pool:
        raise LookupError(f"unknown chain pool {pool_name!r}; run `sb chain` to see pools or `sb chain pool {pool_name} --host <h>`")
    name = (b.get("name") or "").strip()
    if not jobs.NAME_RE.match(name):
        raise ValueError("--name: letters, digits, . _ - up to 40 characters, starting with a letter or digit")
    argv = b.get("argv") or []
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("a command is required after --")
    soak = 1 if b.get("soak") else 0
    threads = int(b["threads"]) if b.get("threads") is not None else 4
    mem_mib = int(b["mem_mib"]) if b.get("mem_mib") is not None else 16384
    gpu_mib = int(b["gpu_mib"]) if b.get("gpu_mib") is not None else (28 * 1024 if pool["gpu_required"] else None)
    hours = float(b["hours"]) if b.get("hours") is not None else (12.0 if soak else 6.0)
    if not (1 <= threads <= 4096) or not (64 <= mem_mib <= 16 * 1024 * 1024) or not (0.01 <= hours <= jobs.MAX_HOURS):
        raise ValueError("--threads 1..4096, --mem >= 0.0625 GiB, --hours 0.01..720")
    if gpu_mib is not None and not (64 <= gpu_mib <= 4 * 1024 * 1024):
        raise ValueError("--gpu: VRAM in GiB, at least 0.0625")
    cwd = (b.get("cwd") or "").strip() or os.path.expanduser("~")
    if not cwd.startswith("/"):
        raise ValueError("--cwd must be absolute")
    lane = (b.get("lane") or "batch").strip()
    if lane not in ("batch", "interactive"):
        raise ValueError("--lane is batch or interactive")
    gpu_uuid = (b.get("gpu_uuid") or "").strip() or None
    if gpu_uuid and not re.fullmatch(r"GPU-[\w-]+", gpu_uuid):
        raise ValueError("--gpu-uuid must look like GPU-...")
    priority = int(b["priority"]) if b.get("priority") is not None else (SOAK_PRIORITY if soak else DEFAULT_PRIORITY)
    after_id = int(b["after_id"]) if b.get("after_id") is not None else None
    if after_id is not None and not hub.s.one("SELECT id FROM chain_tasks WHERE id=?", (after_id,)):
        raise LookupError(f"no chain task #{after_id} for --after")
    after_job = (b.get("after_job") or "").strip() or None
    if after_job and not hub.s.one("SELECT id FROM jobs WHERE id=?", (after_job,)):
        raise LookupError(f"no job {after_job} for --after-job")
    max_runs = int(b["max_runs"]) if b.get("max_runs") is not None else None
    if max_runs is not None and max_runs < 1:
        raise ValueError("--max-runs must be >= 1")
    max_attempts = max(1, int(b["max_attempts"])) if b.get("max_attempts") is not None else 5
    raw_notify = b.get("notify") or []
    notify = [x.strip() for x in (raw_notify.split(",") if isinstance(raw_notify, str) else raw_notify) if str(x).strip()]
    agent = (b.get("agent") or b.get("from") or "owner").strip()
    project = b.get("project")
    if not project:
        ag = hub.s.agent(agent)
        project = ag["project"] if ag else "switchboard"
    with collar._COLLAR_LOCK:
        collar.check_egress(
            hub, b.get("agent") or b.get("from"), "chain",
            byte_len=len(json.dumps(b, default=str).encode("utf-8")),
        )
        ts = now()
        with hub.s.tx():
            cur = hub.s.x(
                """INSERT INTO chain_tasks(pool,name,project,agent,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,hours,lane,
                   priority,after_id,after_job,soak,max_runs,runs_done,max_attempts,attempts,notify,state,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,0,?,'queued',?,?)""",
                (pool_name, name, project, agent, cwd, json.dumps(argv), threads, mem_mib, gpu_mib, gpu_uuid, hours, lane,
                 priority, after_id, after_job, soak, max_runs, max_attempts, json.dumps(notify), ts, ts),
            )
            tid = cur.lastrowid
    try:
        dispatch(hub, only_pool=pool_name)
    except Exception:
        pass
    return _task_view(hub.s.one("SELECT * FROM chain_tasks WHERE id=?", (tid,)))


def _task_row(hub, tid, *, do_init=True):
    if do_init:
        init(hub.s)
    r = hub.s.one("SELECT * FROM chain_tasks WHERE id=?", (int(tid),))
    if not r:
        raise LookupError(f"no chain task #{tid}")
    return dict(r)


def show(hub, tid):
    t = _task_view(_task_row(hub, tid))
    if t.get("job_id"):
        j = hub.s.one("SELECT id, state, host, reason, exit_code, started_at, finished_at FROM jobs WHERE id=?",
                      (t["job_id"],))
        if j:
            t["job"] = dict(j)
    return t


def action(hub, tid, act, who="owner"):
    """pause | resume | cancel | retry one chain task."""
    blen = len(str(act or "").encode("utf-8"))
    collar.check_egress(hub, who, "chain", byte_len=blen)
    r = _task_row(hub, tid)
    should_dispatch = False
    if act == "cancel" and r["state"] == "running" and r.get("job_id"):
        try:
            jobs.stop(hub, r["job_id"], who, reason=f"chain #{tid} cancelled")
        except Exception:
            pass
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, who, "chain", byte_len=blen)
        with hub.s.tx():
            r = _task_row(hub, tid, do_init=False)
            ts = now()
            if act == "pause":
                if r["state"] in ("done", "cancelled"):
                    raise ValueError(f"chain #{tid} is already {r['state']}")
                hub.s.x("UPDATE chain_tasks SET state='paused', updated_at=? WHERE id=?", (ts, r["id"]))
            elif act == "resume":
                if r["state"] not in ("paused", "failed"):
                    raise ValueError(f"chain #{tid} is {r['state']}, not paused/failed")
                hub.s.x("UPDATE chain_tasks SET state='queued', retry_after=NULL, last_error=NULL, updated_at=? WHERE id=?",
                        (ts, r["id"]))
                should_dispatch = True
            elif act == "retry":
                if r["state"] == "running":
                    raise ValueError(f"chain #{tid} is running")
                hub.s.x("UPDATE chain_tasks SET state='queued', attempts=0, retry_after=NULL, last_error=NULL, "
                        "finished_at=NULL, updated_at=? WHERE id=?", (ts, r["id"]))
                should_dispatch = True
            elif act == "cancel":
                hub.s.x("UPDATE chain_tasks SET state='cancelled', finished_at=?, updated_at=? WHERE id=?",
                        (ts, ts, r["id"]))
            else:
                raise ValueError(f"unknown action {act!r}")
    if should_dispatch:
        try:
            dispatch(hub, only_pool=r["pool"])
        except Exception:
            pass
    return show(hub, tid)


# ---------- pool telemetry ----------
def _host_gpu_slots(hub, cfg, host_name):
    """(free_cards, total_cards) for host_name using gpu-workboard when available, else host probe + open jobs.
    Always excludes PARKED_LABELS and desktop display cards."""
    h = None
    try:
        h = hosts.host(cfg, host_name)
    except LookupError:
        return [], 0
    row = hub.s.one("SELECT doc, ok FROM hosts WHERE name=?", (host_name,))
    if not row or not row["ok"] or not row["doc"]:
        return [], 0
    doc = json.loads(row["doc"])
    gpus = doc.get("gpus") or []
    # Map workboard cards by uuid for accurate free/held telemetry
    wb = jobs.placers_view(hub, cfg).get("workboard") or {}
    wb_by_uuid = {c.get("uuid"): c for c in (wb.get("cards") or []) if c.get("uuid")}
    open_uuids = {r["gpu_uuid"] for r in hub.s.q(
        "SELECT gpu_uuid FROM jobs WHERE host=? AND state IN ('queued','running','stopping') AND gpu_uuid IS NOT NULL",
        (host_name,))}
    # If there is an unpinned queued GPU job waiting on this host, reserve one slot
    unpinned_q = hub.s.one(
        "SELECT COUNT(*) n FROM jobs WHERE (host=? OR host_pref=?) AND state='queued' AND gpu_mib IS NOT NULL AND gpu_uuid IS NULL",
        (host_name, host_name),
    )["n"]

    eligible = []
    free = []
    for g in gpus:
        uuid = g.get("uuid")
        if not uuid:
            continue
        wbc = wb_by_uuid.get(uuid)
        label = (wbc or {}).get("label") or g.get("name") or uuid
        if label in PARKED_LABELS:
            continue
        if h.get("desktop") and g.get("display") and (cfg.get("jobs") or {}).get("display_gpu", "avoid") == "avoid":
            continue
        eligible.append(uuid)
        if uuid in open_uuids:
            continue
        compute_procs = g.get("procs") or []
        if wbc:
            if wbc.get("fresh") is False:
                continue
            held = float(wbc.get("held_mib") or 0)
            active_jobs = wbc.get("active_jobs") or []
            total = float(wbc.get("total_mib") or g.get("vram_total_mib") or 0)
            used = float(wbc.get("used_mib") if wbc.get("used_mib") is not None else (g.get("vram_used_mib") or 0))
            free_mib = float(wbc.get("free_mib") if wbc.get("free_mib") is not None else max(0.0, total - used))
            # Desktop hosts carry ~1.8-4 GiB of compositor VRAM even when compute-idle.
            idle_vram_cap = max(4096.0, total * 0.10) if h.get("desktop") else 1500.0
            if held == 0 and not active_jobs and not compute_procs and used < idle_vram_cap and free_mib > 0:
                free.append({"uuid": uuid, "label": label, "free_mib": int(free_mib), "total_mib": int(total)})
        else:
            used = float(g.get("vram_used_mib") or 0)
            total = float(g.get("vram_total_mib") or 0)
            idle_vram_cap = max(4096.0, total * 0.10) if h.get("desktop") else 1500.0
            if not compute_procs and used < idle_vram_cap and total > 0:
                free.append({"uuid": uuid, "label": label, "free_mib": int(total - used), "total_mib": int(total)})
    if unpinned_q and free:
        free = free[unpinned_q:]
    return free, len(eligible)


def _dep_status(hub, task):
    """('ready'|'wait'|'blocked', reason) for a queued task's --after / --after-job dependencies."""
    if task.get("after_id"):
        up = hub.s.one("SELECT id, state, runs_done FROM chain_tasks WHERE id=?", (task["after_id"],))
        if not up:
            return "blocked", f"missing upstream chain #{task['after_id']}"
        if up["state"] in ("failed", "cancelled"):
            return "blocked", f"upstream chain #{up['id']} {up['state']}"
        if up["state"] != "done" and not (up["runs_done"] and up["runs_done"] > 0):
            return "wait", f"waiting on chain #{up['id']} ({up['state']})"
    if task.get("after_job"):
        j = hub.s.one("SELECT id, state FROM jobs WHERE id=?", (task["after_job"],))
        if not j:
            return "blocked", f"missing upstream job {task['after_job']}"
        if j["state"] in ("failed", "stopped", "lost", "refused"):
            return "blocked", f"upstream job {j['id']} {j['state']}"
        if j["state"] != "finished":
            return "wait", f"waiting on job {j['id']} ({j['state']})"
    if task.get("retry_after") and epoch(task["retry_after"]) > time.time():
        return "wait", f"retry backoff until {task['retry_after']}"
    return "ready", ""


# ---------- reconcile, dispatch, alert ----------
def reconcile(hub):
    """Advance running chain tasks whose underlying sb jobs finished, failed, stopped, or were preempted."""
    init(hub.s)
    events = []
    pools = {r["name"]: dict(r) for r in hub.s.q("SELECT * FROM chain_pools")}
    running = [dict(r) for r in hub.s.q("SELECT * FROM chain_tasks WHERE state='running' ORDER BY id")]
    for t in running:
        jid = t.get("job_id")
        if not jid:
            continue
        j = hub.s.one("SELECT * FROM jobs WHERE id=?", (jid,))
        if not j or j["state"] in jobs.OPEN:
            continue
        ts = now()
        pool_row = pools.get(t["pool"])
        recips = _recipients(hub, t, pool_row)
        jstate = j["state"]
        reason = j.get("reason") or f"exit {j.get('exit_code')}"
        if jstate == "finished":
            runs_done = int(t.get("runs_done") or 0) + 1
            keep_soak = bool(t.get("soak")) and (t.get("max_runs") is None or runs_done < int(t["max_runs"]))
            if keep_soak:
                hub.s.x(
                    "UPDATE chain_tasks SET state='queued', runs_done=?, attempts=0, job_id=NULL, "
                    "retry_after=NULL, last_error=NULL, updated_at=? WHERE id=?",
                    (runs_done, ts, t["id"]),
                )
                msg = (f"[CHAIN SOAK DONE -> RE-QUEUED] #{t['id']} {t['name']} on {t['pool']} "
                       f"(job {jid} exited 0; run {runs_done}"
                       + (f"/{t['max_runs']}" if t.get("max_runs") else "")
                       + "). Automatically chaining next run.")
                _send_agents(hub, recips, msg, f"chain-soak:{t['id']}:{runs_done}")
                events.append(("soak_requeued", t["id"], jid))
            else:
                hub.s.x(
                    "UPDATE chain_tasks SET state='done', runs_done=?, attempts=0, last_error=NULL, "
                    "finished_at=?, updated_at=? WHERE id=?",
                    (runs_done, ts, ts, t["id"]),
                )
                nxt = hub.s.one(
                    "SELECT id, name FROM chain_tasks WHERE state='queued' AND (after_id=? OR pool=?) "
                    "ORDER BY (after_id=?) DESC, priority ASC, soak ASC, id ASC LIMIT 1",
                    (t["id"], t["pool"], t["id"]),
                )
                chain_note = f" Chaining next: #{nxt['id']} {nxt['name']}." if nxt else ""
                msg = (f"[CHAIN DONE] #{t['id']} {t['name']} on {t['pool']} finished exit 0 "
                       f"(job {jid}, runs={runs_done}).{chain_note}")
                _send_agents(hub, recips, msg, f"chain-done:{t['id']}:{jid}")
                events.append(("done", t["id"], jid))
        elif jstate == "preempted":
            # Preemption never loses a soak or chained job and never burns retry attempts.
            hub.s.x(
                "UPDATE chain_tasks SET state='queued', job_id=NULL, retry_after=NULL, last_error=?, updated_at=? "
                "WHERE id=?",
                (f"preempted ({jid}): auto-requeued", ts, t["id"]),
            )
            msg = (f"[CHAIN PREEMPTED -> AUTO-REQUEUED] #{t['id']} {t['name']} on {t['pool']} "
                   f"(job {jid} preempted by gpu-workboard); waiting for next free card.")
            _send_agents(hub, recips, msg, f"chain-preempt:{t['id']}:{jid}")
            events.append(("preempted_requeued", t["id"], jid))
        elif jstate == "stopped":
            hub.s.x(
                "UPDATE chain_tasks SET state='paused', last_error=?, updated_at=? WHERE id=?",
                (f"stopped ({jid}): {reason}", ts, t["id"]),
            )
            msg = f"[CHAIN PAUSED] #{t['id']} {t['name']} on {t['pool']} paused because job {jid} was stopped ({reason})."
            _send_agents(hub, recips, msg, f"chain-stop:{t['id']}:{jid}")
            events.append(("paused", t["id"], jid))
        else:
            attempts = int(t.get("attempts") or 0) + 1
            max_att = int(t.get("max_attempts") or 5)
            if attempts < max_att and jstate != "refused":
                retry_at = iso_from_epoch(time.time() + RETRY_BACKOFF_S)
                hub.s.x(
                    "UPDATE chain_tasks SET state='queued', attempts=?, job_id=NULL, retry_after=?, "
                    "last_error=?, updated_at=? WHERE id=?",
                    (attempts, retry_at, f"{jstate} ({jid}): {reason}"[:240], ts, t["id"]),
                )
                msg = (f"[CHAIN RETRY {attempts}/{max_att}] #{t['id']} {t['name']} on {t['pool']} "
                       f"({jstate}: {reason}, job {jid}); retrying in {RETRY_BACKOFF_S}s.")
                _send_agents(hub, recips, msg, f"chain-retry:{t['id']}:{attempts}")
                events.append(("retry", t["id"], jid))
            else:
                hub.s.x(
                    "UPDATE chain_tasks SET state='failed', attempts=?, last_error=?, finished_at=?, updated_at=? "
                    "WHERE id=?",
                    (attempts, f"{jstate} ({jid}): {reason}"[:240], ts, ts, t["id"]),
                )
                msg = (f"[CHAIN FAILED] #{t['id']} {t['name']} on {t['pool']} failed after {attempts}/{max_att} "
                       f"attempts ({jstate}: {reason}, job {jid}). Use `sb chain retry {t['id']}` once fixed.")
                _send_agents(hub, recips, msg, f"chain-fail:{t['id']}:{jid}")
                events.append(("failed", t["id"], jid))
    return events


def dispatch(hub, only_pool=None):
    """Launch eligible queued chain tasks onto free cards/slots of each unpaused pool."""
    init(hub.s)
    cfg = hosts.load_config()
    halted = hosts.halted_hosts(hub, cfg)
    q = "SELECT * FROM chain_pools WHERE paused=0"
    args = ()
    if only_pool:
        q += " AND name=?"
        args = (only_pool,)
    pools = [dict(r) for r in hub.s.q(q + " ORDER BY name", args)]
    launched = []
    for p in pools:
        if p["host"] in halted:
            continue
        queued = [dict(r) for r in hub.s.q(
            "SELECT * FROM chain_tasks WHERE pool=? AND state='queued' ORDER BY priority ASC, soak ASC, id ASC",
            (p["name"],),
        )]
        if not queued:
            continue
        free_cards = []
        if p["gpu_required"]:
            free_cards, _ = _host_gpu_slots(hub, cfg, p["host"])
            if not free_cards:
                continue
        for t in queued:
            from . import inbox
            if inbox.dispatch_paused(hub.s, project=t.get("project"), agent=t.get("agent")):
                continue
            status, _ = _dep_status(hub, t)
            if status != "ready":
                continue
            chosen_uuid = t.get("gpu_uuid")
            if p["gpu_required"]:
                need_mib = int(t.get("gpu_mib") or 28 * 1024)
                if chosen_uuid:
                    match = next((c for c in free_cards if c["uuid"] == chosen_uuid and c["free_mib"] >= need_mib), None)
                else:
                    match = next((c for c in free_cards if c["free_mib"] >= need_mib), None)
                if not match:
                    continue
                chosen_uuid = match["uuid"]
                free_cards = [c for c in free_cards if c["uuid"] != chosen_uuid]
            sub = {
                "name": t["name"],
                "project": t["project"],
                "agent": t["agent"] or "owner",
                "host": p["host"],
                "cwd": t["cwd"],
                "argv": json.loads(t["argv"] or "[]"),
                "threads": t["threads"],
                "mem_mib": t["mem_mib"],
                "gpu_mib": t["gpu_mib"] if p["gpu_required"] else None,
                "gpu_uuid": chosen_uuid if p["gpu_required"] else None,
                "hours": t["hours"],
                "lane": t["lane"] or "batch",
            }
            try:
                j = jobs.submit(hub, sub)
            except Exception as e:
                hub.s.x("UPDATE chain_tasks SET last_error=?, updated_at=? WHERE id=?",
                        (f"submit error: {e}"[:240], now(), t["id"]))
                continue
            if j["state"] not in ("running", "queued"):
                hub.s.x("UPDATE chain_tasks SET last_error=?, updated_at=? WHERE id=?",
                        (f"not launched ({j['state']}): {j.get('reason') or ''}"[:240], now(), t["id"]))
                continue
            ts = now()
            hub.s.x(
                "UPDATE chain_tasks SET state='running', job_id=?, started_at=?, retry_after=NULL, "
                "last_error=NULL, updated_at=? WHERE id=?",
                (j["id"], ts, ts, t["id"]),
            )
            tag = "SOAK" if t["soak"] else "TASK"
            msg = (f"[CHAIN RUNNING {tag}] #{t['id']} {t['name']} -> job {j['id']} on {p['host']}"
                   + (f" ({chosen_uuid[:12]})" if chosen_uuid else "")
                   + f" (pool {p['name']}, state={j['state']}).")
            _send_agents(hub, _recipients(hub, t, p), msg, f"chain-run:{t['id']}:{j['id']}")
            launched.append((t["id"], j["id"]))
            if not p["gpu_required"]:
                break  # dispatch at most one CPU task per pool per tick to avoid burst oversubscription
    return launched


def check_alerts(hub):
    """Proactively message pool notify_agents when queue depth < min_queue or clean GPUs sit idle."""
    init(hub.s)
    cfg = hosts.load_config()
    halted = hosts.halted_hosts(hub, cfg)
    fired = []
    now_s = time.time()
    for p in [dict(r) for r in hub.s.q("SELECT * FROM chain_pools WHERE paused=0 ORDER BY name")]:
        targets = _jlist(p["notify_agents"])
        if not targets or p["host"] in halted:
            continue
        min_q = int(p["min_queue"] or 0)
        cool = int(p["alert_cooldown_s"] or 900)
        queued_n = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND state='queued'", (p["name"],))["n"]
        running_n = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND state='running'", (p["name"],))["n"]
        soak_n = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND soak=1 AND state IN ('queued','running')",
                           (p["name"],))["n"]
        free_cards, total_cards = _host_gpu_slots(hub, cfg, p["host"]) if p["gpu_required"] else ([], 0)
        free_n = len(free_cards)
        reason = None
        if p["gpu_required"] and free_n > 0 and queued_n == 0:
            reason = f"idle_gpus:{free_n}/{total_cards}"
        elif min_q > 0 and queued_n < min_q and soak_n == 0:
            reason = f"low_queue:{queued_n}<{min_q}"
        if not reason:
            continue
        last_at = epoch(p["last_alert_at"])
        urgent_drop = reason.startswith("idle_gpus:") and not (p.get("last_alert_reason") or "").startswith("idle_gpus:")
        if not urgent_drop and last_at and (now_s - last_at) < cool:
            continue
        kind = "IDLE_POOL_ALERT" if reason.startswith("idle_gpus:") else "LOW_QUEUE_ALERT"
        card_txt = f", free_gpus={free_n}/{total_cards}" if p["gpu_required"] else ""
        msg = (f"[{kind}] {p['name']} ({p['host']}): queued={queued_n} (min={min_q}), running={running_n}"
               f"{card_txt}. Enqueue follow-on or standing soak work with: "
               f"`sb chain add --pool {p['name']} --name <name> --threads 4 --mem 16 --gpu 28 [--soak] -- <cmd>`")
        ts = now()
        sent = _send_agents(hub, targets, msg, f"chain-alert:{p['name']}:{int(now_s // 60)}")
        if sent:
            hub.s.x("UPDATE chain_pools SET last_alert_at=?, last_alert_reason=?, updated_at=? WHERE name=?",
                    (ts, reason, ts, p["name"]))
            fired.append({"pool": p["name"], "kind": kind, "reason": reason, "sent": sent})
    return fired


def tick(hub):
    """One hub fleet-tick pass: reconcile finished/preempted chain jobs, chain next work, and alert on idle pools."""
    rec = reconcile(hub)
    launched = dispatch(hub)
    alerts = check_alerts(hub)
    return {"reconciled": rec, "launched": launched, "alerts": alerts}


def status(hub, pool=None, include_all=False):
    """Live overview of pools (with free/total GPU counts) and chain tasks."""
    init(hub.s)
    cfg = hosts.load_config()
    pq = "SELECT * FROM chain_pools" + (" WHERE name=?" if pool else "") + " ORDER BY name"
    pools = []
    for r in hub.s.q(pq, (pool,) if pool else ()):
        pv = _pool_view(r)
        counts = {row["state"]: row["n"] for row in hub.s.q(
            "SELECT state, COUNT(*) n FROM chain_tasks WHERE pool=? GROUP BY state", (r["name"],))}
        soaks = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND soak=1 AND state IN ('queued','running')",
                          (r["name"],))["n"]
        pv["counts"] = counts
        pv["soaks"] = soaks
        if r["gpu_required"]:
            free, total = _host_gpu_slots(hub, cfg, r["host"])
            pv["free_gpus"] = len(free)
            pv["total_gpus"] = total
            pv["free_cards"] = [c["label"] for c in free]
        pools.append(pv)
    tq = "SELECT * FROM chain_tasks"
    conds, args = [], []
    if pool:
        conds.append("pool=?")
        args.append(pool)
    if not include_all:
        conds.append("state IN ('queued','running','paused')")
    if conds:
        tq += " WHERE " + " AND ".join(conds)
    tq += " ORDER BY (state='running') DESC, (state='queued') DESC, priority ASC, id ASC LIMIT 200"
    tasks = []
    for r in hub.s.q(tq, tuple(args)):
        tv = _task_view(r)
        if tv["state"] == "queued":
            st, why = _dep_status(hub, r)
            if st != "ready":
                tv["dep_status"] = st
                tv["dep_reason"] = why
        tasks.append(tv)
    return {"pools": pools, "tasks": tasks}


# Re-export counterfactual fractal branch search orchestrator from branches.py
run_branch_search = branches.run_branch_search
list_branch_searches = branches.list_searches
get_branch_search = branches.get_search
