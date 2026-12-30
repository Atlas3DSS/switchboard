"""Durable Switchboard job chaining, standing soak backfill, and fleet pool keeper.

Keeps local GPU/CPU pools continuously fed without relying on an LLM to babysit long-running jobs:
  - Priority queues per pool (configured via `sb chain pool` or `SB_CHAIN_POOLS`).
  - Sequential/DAG chaining (--after <chain_id> or --after-job <job_id>).
  - Standing repeating soak backfill (--soak [--max-runs N]): automatically re-queues on exit 0 and on
    gpu-workboard preemption so long soak jobs never get dropped when a higher-priority job borrows a card.
  - Proactive Switchboard messaging (sb send via hub.s.enqueue) on start, chain-completion, retry, failure,
    LOW_QUEUE_ALERT (queued < min_queue), and IDLE_POOL_ALERT (clean idle cards with nothing queued).
  - Strictly respects sb halt, gpu-workboard leases, and respects any parked GPU labels in SB_CHAIN_PARKED_LABELS.
"""
import json
import os
import re
import threading
import time

from . import barrier, branches, collar, hosts, jobs
from .store import epoch, iso_from_epoch, now

_POOL_DISPATCH_LOCKS = {}
_POOL_LOCKS_GUARD = threading.Lock()
_DISPATCHING_STALE_S = 120


def _pool_lock(pool_name):
    """Return per-pool single-flight mutex preventing concurrent dispatch races on the same pool."""
    with _POOL_LOCKS_GUARD:
        lk = _POOL_DISPATCH_LOCKS.get(pool_name)
        if lk is None:
            lk = threading.Lock()
            _POOL_DISPATCH_LOCKS[pool_name] = lk
        return lk

POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
PARKED_LABELS = frozenset(x.strip() for x in os.environ.get("SB_CHAIN_PARKED_LABELS", "").split(",") if x.strip())
RETRY_BACKOFF_S = 60
SOAK_PRIORITY = 90
DEFAULT_PRIORITY = 50
DEFAULT_SHORT_BACKFILL_MAX_HOURS = 1.0  # <= 60 min high-ROI short ablation backfill
DEFAULT_MULTI_GPU_CATCH_CAP = 2         # <= 2 instant-catch slots on >=3-GPU pools (default 2-3 cap)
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
  max_idle_gpus INTEGER DEFAULT NULL,
  short_backfill_max_hours REAL DEFAULT 1.0,
  enforce_catch_slots INTEGER DEFAULT 1,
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
        cols = {r["name"] for r in store.q("PRAGMA table_info(chain_pools)")}
        for col_name, col_def in (
            ("max_idle_gpus", "INTEGER DEFAULT NULL"),
            ("short_backfill_max_hours", "REAL DEFAULT 1.0"),
            ("enforce_catch_slots", "INTEGER DEFAULT 1"),
        ):
            if col_name not in cols:
                store.db.execute(f"ALTER TABLE chain_pools ADD COLUMN {col_name} {col_def}")
        tcols = {r["name"] for r in store.q("PRAGMA table_info(chain_tasks)")}
        for col_name, col_def in (
            ("after_policy", "TEXT DEFAULT 'on_success'"),
            ("division", "TEXT DEFAULT ''"),
            ("regime", "TEXT DEFAULT ''"),
            ("receipt_path", "TEXT DEFAULT ''"),
            ("attest_id", "TEXT DEFAULT ''"),
            ("auto_ingest", "INTEGER DEFAULT 0"),
            ("is_publish_hook", "INTEGER DEFAULT 0"),
            ("launch_profile", "TEXT DEFAULT ''"),
            ("env_json", "TEXT DEFAULT '{}'"),
            ("liveness_check_s", "INTEGER DEFAULT 15"),
            ("eta_cap_hours", "REAL"),
            ("progress_regex", "TEXT DEFAULT ''"),
            ("fail_regex", "TEXT DEFAULT ''"),
            ("watch_children", "INTEGER DEFAULT 0"),
            ("metric_regex", "TEXT DEFAULT ''"),
        ):
            if col_name not in tcols:
                store.db.execute(f"ALTER TABLE chain_tasks ADD COLUMN {col_name} {col_def}")
        ts = now()
        for p in DEFAULT_POOLS:
            store.x(
                "INSERT OR IGNORE INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,"
                "paused,max_idle_gpus,short_backfill_max_hours,enforce_catch_slots,updated_at) "
                "VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                (p["name"], p["host"], p["gpu_required"], p["min_queue"], p["alert_cooldown_s"],
                 json.dumps(p["notify_agents"]), p.get("max_idle_gpus"),
                 float(p.get("short_backfill_max_hours") or DEFAULT_SHORT_BACKFILL_MAX_HOURS),
                 int(p.get("enforce_catch_slots", 1 if p["gpu_required"] else 0)), ts),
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


def _effective_catch_cap(pool_row, total_gpus):
    """Maximum idle GPUs allowed as instant-catch slots before BLOCKED_GLASS_ALERT / gate fires.

    Defaults: 0 on 1-GPU pools (>=1 free triggers), 1 on 2-GPU pools, 2 on >=3-GPU pools (configurable via max_idle_gpus).
    """
    if not pool_row or not pool_row.get("gpu_required"):
        return 0
    raw = pool_row.get("max_idle_gpus")
    if raw is not None:
        return max(0, int(raw))
    tot = int(total_gpus or 0)
    if tot >= 3:
        return DEFAULT_MULTI_GPU_CATCH_CAP
    if tot == 2:
        return 1
    return 0


def _short_max_hours(pool_row):
    raw = pool_row.get("short_backfill_max_hours") if pool_row else None
    try:
        v = float(raw) if raw is not None else DEFAULT_SHORT_BACKFILL_MAX_HOURS
    except (TypeError, ValueError):
        v = DEFAULT_SHORT_BACKFILL_MAX_HOURS
    return max(0.05, v)


def _pool_view(r):
    return {
        "name": r["name"],
        "host": r["host"],
        "gpu_required": bool(r["gpu_required"]),
        "min_queue": int(r["min_queue"] or 0),
        "alert_cooldown_s": int(r["alert_cooldown_s"] or 900),
        "notify_agents": _jlist(r["notify_agents"]),
        "paused": bool(r["paused"]),
        "max_idle_gpus": int(r["max_idle_gpus"]) if r.get("max_idle_gpus") is not None else None,
        "short_backfill_max_hours": _short_max_hours(r),
        "enforce_catch_slots": bool(r.get("enforce_catch_slots", 1 if r["gpu_required"] else 0)),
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
        "after_policy": (r.get("after_policy") or "on_success"),
        "division": (r.get("division") or ""),
        "regime": (r.get("regime") or ""),
        "receipt_path": (r.get("receipt_path") or ""),
        "attest_id": (r.get("attest_id") or ""),
        "auto_ingest": bool(r.get("auto_ingest")),
        "is_publish_hook": bool(r.get("is_publish_hook")),
        "launch_profile": (r.get("launch_profile") or ""),
        "liveness_check_s": int(r["liveness_check_s"]) if r.get("liveness_check_s") is not None else 15,
        "eta_cap_hours": float(r["eta_cap_hours"]) if r.get("eta_cap_hours") is not None else None,
        "progress_regex": (r.get("progress_regex") or ""),
        "fail_regex": (r.get("fail_regex") or ""),
        "watch_children": bool(r.get("watch_children")),
        "metric_regex": (r.get("metric_regex") or ""),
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


def _is_privileged(hub, actor, is_owner=False):
    if is_owner or actor in (None, "", "owner", "system"):
        return True
    ag = hub.s.agent(actor) if actor else None
    return bool(ag and ag.get("project") and barrier.unlimited(ag["project"]))


# ---------- CRUD ----------
def upsert_pool(hub, name, upd, *, actor=None, is_owner=False):
    """Create or update a pool's host, min_queue, catch-slot cap, alert_cooldown_s, notify_agents, or paused flag."""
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

    priv = _is_privileged(hub, act, is_owner=is_owner)
    if "max_idle_gpus" in upd and upd["max_idle_gpus"] is not None:
        max_idle = int(upd["max_idle_gpus"])
        if max_idle < 0 or max_idle > 64:
            raise ValueError("--max-idle-gpus must be between 0 and 64")
        if not priv and max_idle > 3:
            raise PermissionError("only owner/switchboard may set max_idle_gpus > 3")
    else:
        max_idle = cur.get("max_idle_gpus") if cur else None
    if "short_backfill_max_hours" in upd and upd["short_backfill_max_hours"] is not None:
        short_h = float(upd["short_backfill_max_hours"])
        if not (0.05 <= short_h <= 24.0):
            raise ValueError("short_backfill_max_hours must be between 0.05 and 24")
        if not priv and short_h > 2.0:
            raise PermissionError("only owner/switchboard may raise short_backfill_max_hours above 2.0h")
    else:
        short_h = float(cur.get("short_backfill_max_hours") or DEFAULT_SHORT_BACKFILL_MAX_HOURS) if cur else DEFAULT_SHORT_BACKFILL_MAX_HOURS
    if "enforce_catch_slots" in upd and upd["enforce_catch_slots"] is not None:
        enf = int(bool(upd["enforce_catch_slots"]))
        if not enf and not priv:
            raise PermissionError("only owner/switchboard may disable enforce_catch_slots on a pool")
    else:
        enf = int(cur.get("enforce_catch_slots", 1 if gpu_req else 0)) if cur else (1 if gpu_req else 0)

    with collar._COLLAR_LOCK:
        collar.check_egress(hub, act, "chain", byte_len=blen)
        ts = now()
        with hub.s.tx():
            hub.s.x(
                """INSERT INTO chain_pools(name,host,gpu_required,min_queue,alert_cooldown_s,notify_agents,paused,
                   max_idle_gpus,short_backfill_max_hours,enforce_catch_slots,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET host=excluded.host, gpu_required=excluded.gpu_required,
                   min_queue=excluded.min_queue, alert_cooldown_s=excluded.alert_cooldown_s,
                   notify_agents=excluded.notify_agents, paused=excluded.paused,
                   max_idle_gpus=excluded.max_idle_gpus,
                   short_backfill_max_hours=excluded.short_backfill_max_hours,
                   enforce_catch_slots=excluded.enforce_catch_slots,
                   updated_at=excluded.updated_at""",
                (name, host, gpu_req, min_q, cool, json.dumps(notify), paused, max_idle, short_h, enf, ts),
            )
    return _pool_view(hub.s.one("SELECT * FROM chain_pools WHERE name=?", (name,)))


def add(hub, b, *, is_owner=False):
    """Enqueue a chained or standing soak task onto a pool and enforce instant-catch backfill policy."""
    collar.check_egress(
        hub, b.get("agent") or b.get("from"), "chain",
        byte_len=len(json.dumps(b, default=str).encode("utf-8")),
    )
    init(hub.s)
    pool_name = (b.get("pool") or "").strip()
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
    cwd = (b.get("cwd") or "").strip() or "/mnt/storage16tb"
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

    after_policy = (b.get("after_policy") or ("always" if b.get("teardown") else "on_success")).strip().lower()
    if after_policy not in ("on_success", "always", "on_failure"):
        raise ValueError(f"after_policy must be on_success, always, or on_failure (got {after_policy!r})")
    division = (b.get("division") or "").strip()[:64]
    regime = (b.get("regime") or "").strip()[:120]
    receipt_path = (b.get("receipt_path") or b.get("receipt") or "").strip()[:400]
    attest_id = (b.get("attest_id") or b.get("attest") or "").strip()[:64]
    is_publish_hook = 1 if (b.get("is_publish_hook") or b.get("_host_publish_trigger")) else 0
    if is_publish_hook:
        auto_ingest = 0  # Publish hooks NEVER re-ingest themselves into the league division
    elif "auto_ingest" in b and b["auto_ingest"] is not None:
        auto_ingest = 1 if b["auto_ingest"] else 0
    else:
        auto_ingest = 1 if (division and receipt_path) else 0
    launch_profile = (b.get("launch_profile") or b.get("profile") or "").strip()[:64]
    from . import launch_profiles as _lp
    caller_env = _lp._norm_env(b.get("env"))
    live_s_in = b.get("liveness_check_s")
    if launch_profile:
        pf = _lp.preflight(
            hub.s, project, launch_profile,
            argv=argv, env=caller_env,
            verify_local_files=(pool["host"] == "devbox"),
            raise_on_fail=True,
        )
        merged_env = pf["merged_env"]
        live_s = int(live_s_in) if live_s_in is not None else int(pf["liveness_check_s"])
        prof_fail_rx = pf.get("fail_regex") or ""
        prof_watch_ch = bool(pf.get("watch_children"))
    else:
        merged_env = caller_env
        live_s = int(live_s_in) if live_s_in is not None else (15 if pool["gpu_required"] else 0)
        prof_fail_rx = ""
        prof_watch_ch = False
    if not (0 <= live_s <= 120):
        raise ValueError("liveness_check_s must be 0..120")

    eta_cap_in = b.get("eta_cap_hours") if b.get("eta_cap_hours") is not None else b.get("eta_cap_h")
    eta_cap_hours = None
    if eta_cap_in is not None and str(eta_cap_in).strip() != "":
        eta_cap_hours = float(eta_cap_in)
        if eta_cap_hours <= 0 or eta_cap_hours > 10000:
            raise ValueError("--eta-cap-h must be > 0 and <= 10000")
    progress_regex = str(b.get("progress_regex") or "").strip()[:300]
    if progress_regex:
        try:
            comp_pr = re.compile(progress_regex)
        except re.error as e:
            raise ValueError(f"invalid --progress-regex {progress_regex!r}: {e}")
        if comp_pr.groups < 1:
            raise ValueError("--progress-regex must contain at least one capturing group for progress percent")
    fail_regex = str(b.get("fail_regex") if b.get("fail_regex") is not None else prof_fail_rx).strip()[:400]
    if fail_regex:
        try:
            re.compile(fail_regex)
        except re.error as e:
            raise ValueError(f"invalid --fail-regex {fail_regex!r}: {e}")
    watch_children = 1 if (bool(b.get("watch_children")) or prof_watch_ch) else 0
    metric_regex = str(b.get("metric_regex") or "").strip()[:300]
    if metric_regex:
        try:
            comp_mr = re.compile(metric_regex)
        except re.error as e:
            raise ValueError(f"invalid --metric-regex {metric_regex!r}: {e}")
        if comp_mr.groups < 1:
            raise ValueError("--metric-regex must contain at least one capturing group for the numeric metric")

    # Unified fail-closed league launch gates (Axiom 0 coprocessor gate, Jan-7 private hold, zero-Hutter-leak, brine_hard/regime nogoods, Sutton regime gate).
    from . import league
    gate_res = league.check_launch_gates(
        hub.s, project, name=name, argv=argv, cwd=cwd,
        division=(division or None), regime=regime,
        attest_id=attest_id, receipt_path=receipt_path,
        axiom_cert_id=(b.get("axiom_cert_id") or b.get("axiom_cert") or ""),
        env=merged_env,
        allow_nogood=bool(b.get("allow_nogood")),
        allow_private_hold=bool(b.get("allow_private_hold")),
        is_privileged=_is_privileged(hub, agent, is_owner=is_owner),
        host_triggered=bool(b.get("_host_publish_trigger")),
    )
    ng_check = gate_res["ng_check"]

    # League high-leverage vs side-lane guard (owner directive 2026-12-28):
    # warn when long (>15m) local micro-polish risks starving an active Vast/high-leverage division.
    lev_check = league.check_leverage_guard(
        hub.s, project, name=name, argv=argv,
        pool=pool_name, host=pool["host"], hours=hours, gpu_mib=gpu_mib,
        division=(division or None),
    )

    # Deterministic anti-gated-pool enforcement (owner directive 2026-12-25):
    # never gate an entire GPU pool behind one upstream --after-job / --after without short (<=60m) runnable ablations queued.
    gate_warning = None
    allow_gated = bool(b.get("allow_gated_pool"))
    if allow_gated and not _is_privileged(hub, agent, is_owner=is_owner):
        raise PermissionError("POOL_GATED_OVERRIDE_OWNER_ONLY: only owner/switchboard may pass --allow-gated-pool")
    if (after_job or after_id is not None) and after_policy == "on_success" and pool["gpu_required"] and bool(pool.get("enforce_catch_slots", 1)) and not allow_gated:
        probe_task = {"after_id": after_id, "after_job": after_job, "after_policy": after_policy, "retry_after": None}
        dep_st, _ = _dep_status(hub, probe_task)
        if dep_st == "wait":
            cfg = hosts.load_config()
            free_cards, total_cards = _host_gpu_slots(hub, cfg, pool["host"])
            if total_cards > 0:
                free_n = len(free_cards)
                catch_cap = _effective_catch_cap(pool, total_cards)
                short_h = _short_max_hours(pool)
                bd = _pool_queue_breakdown(hub, pool_name, short_max_hours=short_h)
                blocker_key = f"job:{after_job}" if after_job else f"chain:#{after_id}"
                same_up_n = bd["upstream_blockers"].get(blocker_key, 0)
                gate_limit = max(2, total_cards - catch_cap) if total_cards >= 2 else 2
                no_short_runnable = (bd["short_backfill_queued"] == 0 and bd["runnable_queued"] == 0)
                if no_short_runnable and (free_n > catch_cap or (same_up_n + 1) >= gate_limit):
                    why_part = (
                        f"{free_n}/{total_cards} free GPUs (> instant-catch cap {catch_cap})"
                        if free_n > catch_cap else
                        f"{same_up_n + 1} tasks would gate >= {gate_limit}/{total_cards} pool slots behind {blocker_key}"
                    )
                    raise ValueError(
                        f"POOL_GATED_WITHOUT_SHORT_BACKFILL: pool {pool_name} has {why_part} with 0 runnable short "
                        f"(<= {int(round(short_h * 60))}m) backfill ablations queued. Queue at least one short runnable "
                        f"p2 ablation first (`sb chain add --pool {pool_name} --name <ablation> --hours {short_h:g} "
                        f"--priority 50 -- <cmd>`) before gating the pool behind {blocker_key}."
                    )
                if bd["short_backfill_queued"] == 0:
                    gate_warning = (
                        f"pool {pool_name} has 0 runnable short (<= {int(round(short_h * 60))}m) backfill ablations queued "
                        f"(free={free_n}/{total_cards}, catch_cap={catch_cap}, gated_on_{blocker_key}={same_up_n + 1}/{gate_limit}); "
                        f"keep p2 short ablations queued to cap idle glass <= {catch_cap}."
                    )

    with collar._COLLAR_LOCK:
        collar.check_egress(
            hub, b.get("agent") or b.get("from"), "chain",
            byte_len=len(json.dumps(b, default=str).encode("utf-8")),
        )
        ts = now()
        with hub.s.tx():
            cur = hub.s.x(
                """INSERT INTO chain_tasks(pool,name,project,agent,cwd,argv,threads,mem_mib,gpu_mib,gpu_uuid,hours,lane,
                   priority,after_id,after_job,after_policy,division,regime,receipt_path,attest_id,auto_ingest,
                   is_publish_hook,launch_profile,env_json,liveness_check_s,
                   eta_cap_hours,progress_regex,fail_regex,watch_children,metric_regex,
                   soak,max_runs,runs_done,max_attempts,attempts,notify,state,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,0,?,'queued',?,?)""",
                (pool_name, name, project, agent, cwd, json.dumps(argv), threads, mem_mib, gpu_mib, gpu_uuid, hours, lane,
                 priority, after_id, after_job, after_policy, division, regime, receipt_path, attest_id, auto_ingest,
                 is_publish_hook, launch_profile, json.dumps(merged_env, sort_keys=True), live_s,
                 eta_cap_hours, progress_regex, fail_regex, watch_children, metric_regex,
                 soak, max_runs, max_attempts, json.dumps(notify), ts, ts),
            )
            tid = cur.lastrowid
    try:
        dispatch(hub, only_pool=pool_name)
    except Exception:
        pass
    out = _task_view(hub.s.one("SELECT * FROM chain_tasks WHERE id=?", (tid,)))
    warns = []
    if gate_warning:
        warns.append(gate_warning)
    if lev_check.get("flagged"):
        warns.append(lev_check["warning"])
    if ng_check["scout_notices"]:
        warns.append("league scout re-probe (regime shifted past prior [F]): " + "; ".join(
            f"[{n['id']} old={n['regime_scope']} -> {n['active_regime']}] {n['rule']}" for n in ng_check["scout_notices"]
        ))
    if ng_check["warnings"]:
        warns.append("league nogoods: " + "; ".join(
            f"[{n['division']}/{n['id']}] {n['rule']}" for n in ng_check["warnings"]
        ))
    if warns:
        out["warning"] = " | ".join(warns)
    if lev_check.get("flagged"):
        out["leverage_guard"] = lev_check
    if ng_check["warnings"] or ng_check["scout_notices"] or ng_check["blocked"]:
        out["league_nogoods"] = ng_check
    return out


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
            # On devbox, avoid the display 3090; PRO 6000 is non-display or explicitly allowed
            if "3090" in (g.get("name") or ""):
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
            # Desktop hosts (devbox PRO 6000) carry ~1.8-4 GiB of Xorg/compositor VRAM even when compute-idle.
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
    """('ready'|'wait'|'blocked', reason) for a queued task's --after / --after-job dependencies (supports teardown `always`)."""
    policy = (task.get("after_policy") or "on_success").strip().lower()
    if task.get("after_id"):
        up = hub.s.one("SELECT id, state, runs_done FROM chain_tasks WHERE id=?", (task["after_id"],))
        if not up:
            return "blocked", f"missing upstream chain #{task['after_id']}"
        ust = up["state"]
        if policy == "always":
            if ust in ("queued", "running"):
                return "wait", f"teardown waiting on chain #{up['id']} ({ust})"
        elif policy == "on_failure":
            if ust == "done" or (up["runs_done"] and up["runs_done"] > 0):
                return "blocked", f"upstream chain #{up['id']} succeeded (on_failure skipped)"
            if ust not in ("failed", "cancelled", "paused"):
                return "wait", f"waiting on chain #{up['id']} ({ust})"
        else:
            if ust in ("failed", "cancelled"):
                return "blocked", f"upstream chain #{up['id']} {ust}"
            if ust != "done" and not (up["runs_done"] and up["runs_done"] > 0):
                return "wait", f"waiting on chain #{up['id']} ({ust})"
    if task.get("after_job"):
        j = hub.s.one("SELECT id, state FROM jobs WHERE id=?", (task["after_job"],))
        if not j:
            return "blocked", f"missing upstream job {task['after_job']}"
        jst = j["state"]
        if policy == "always":
            if jst in jobs.OPEN:
                return "wait", f"teardown waiting on job {j['id']} ({jst})"
        elif policy == "on_failure":
            if jst == "finished":
                return "blocked", f"upstream job {j['id']} finished (on_failure skipped)"
            if jst in jobs.OPEN:
                return "wait", f"waiting on job {j['id']} ({jst})"
        else:
            if jst in ("failed", "stopped", "lost", "refused"):
                return "blocked", f"upstream job {j['id']} {jst}"
            if jst != "finished":
                return "wait", f"waiting on job {j['id']} ({jst})"
    if task.get("retry_after") and epoch(task["retry_after"]) > time.time():
        return "wait", f"retry backoff until {task['retry_after']}"
    return "ready", ""


def _extract_metric_from_job(hub, job, pattern, *, tail_fn=None):
    """Extract latest finite float matched by group(1) of `pattern` from `job`'s recent log tail."""
    if not pattern or not job:
        return None
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        return None
    try:
        if tail_fn is not None:
            text = tail_fn(hub, job)
        else:
            from . import autopilot
            text = autopilot._fetch_job_tail(hub, job, lines=60)
    except Exception:
        return None
    last_val = None
    for m in rx.finditer(text or ""):
        try:
            v = float(m.group(1))
            if v == v and abs(v) != float("inf"):
                last_val = v
        except (IndexError, TypeError, ValueError):
            continue
    return last_val


# ---------- reconcile, dispatch, alert ----------
def reconcile(hub, *, tail_fn=None):
    """Advance running chain tasks whose underlying sb jobs finished, failed, stopped, or were preempted."""
    init(hub.s)
    events = []
    # Crash recovery: release any stale 'dispatching' CAS lock left behind if the hub exited mid-submit
    now_s = time.time()
    for drow in [dict(r) for r in hub.s.q("SELECT id, updated_at FROM chain_tasks WHERE state='dispatching' AND job_id IS NULL")]:
        upd_e = epoch(drow.get("updated_at")) or 0.0
        if (now_s - upd_e) >= _DISPATCHING_STALE_S:
            hub.s.x(
                "UPDATE chain_tasks SET state='queued', last_error='recovered stale dispatching lock', updated_at=? "
                "WHERE id=? AND state='dispatching' AND job_id IS NULL",
                (now(), drow["id"]),
            )
            events.append(("recovered_dispatching", drow["id"], None))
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
                from . import league as _lg_s
                if not _lg_s.is_signal_only(hub.s, t.get("project")):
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
                from . import league
                ingest_note = ""
                is_champ_event = False
                is_ingest_fail = False
                proj_t = t.get("project")
                div_t = (t.get("division") or "").strip()
                metric_rx_t = (t.get("metric_regex") or "").strip()
                is_pub_t = bool(t.get("is_publish_hook") or (t.get("agent") == "system" and str(t.get("name") or "").startswith("pub-")))
                if is_pub_t:
                    if proj_t and jid:
                        try:
                            league.closeout_job(hub.s, proj_t, jid, status="logged", note=f"publish-hook {t['name']} exit 0", actor="system")
                        except Exception:
                            pass
                    ingest_note = " [PUBLISH_HOOK_DONE: auto_ingest=off]"
                elif proj_t and div_t and (t.get("auto_ingest") or t.get("receipt_path") or league.get_loop_config(hub.s, proj_t).get("host_auto_ingest")):
                    try:
                        ires = league.host_ingest_receipt(hub.s, proj_t, {
                            "division": div_t, "name": t["name"],
                            "receipt_path": t.get("receipt_path") or "",
                            "job_id": jid, "attest_id": t.get("attest_id") or "",
                            "regime": t.get("regime") or "",
                        }, actor="system", hub=hub)
                        if ires.get("poker_event") or (ires.get("publish") and ires["publish"].get("status") == "ready"):
                            league.deliver_pending_pokes(hub, project=proj_t)
                        pub_s = ""
                        if isinstance(ires.get("publish"), dict):
                            ps = ires["publish"]
                            pub_s = f" publish={ps['status']}" + (f"(#{ps['chain_task_id']})" if ps.get("chain_task_id") else "")
                        if ires["accepted"]:
                            is_champ_event = True
                            ingest_note = f" [HOST_INGEST: PROMOTED [T:CHAMP] {ires['entry']['id']} val={ires['entry']['primary_value']}{pub_s}]"
                        else:
                            is_ingest_fail = True
                            ingest_note = f" [HOST_INGEST: REJECTED [F] + BRINE {(ires.get('nogood') or {}).get('id', '')} ({'; '.join(ires['reasons'][:2])})]"
                    except Exception as e:
                        is_ingest_fail = True
                        ingest_note = f" [HOST_INGEST_ERR: {str(e)[:120]}]"
                elif proj_t and div_t and metric_rx_t:
                    # Optional auto-metric closeout on exit-0 chains: wake agent ONLY on new champion beat!
                    mval = _extract_metric_from_job(hub, j, metric_rx_t, tail_fn=tail_fn)
                    if mval is not None:
                        try:
                            drow = hub.s.one("SELECT direction, trusted_champion_id FROM league_divisions WHERE project=? AND slug=?", (proj_t, div_t))
                            direction = (drow.get("direction") if drow else "min") or "min"
                            crow = hub.s.one("SELECT primary_value FROM league_entries WHERE id=?", (drow["trusted_champion_id"],)) if (drow and drow.get("trusted_champion_id")) else None
                            cval = float(crow["primary_value"]) if (crow and crow.get("primary_value") is not None) else None
                            beats = (cval is None) or ((mval < cval) if direction == "min" else (mval > cval))
                            cfg_p = league.get_loop_config(hub.s, proj_t)
                            if beats:
                                is_champ_event = True
                                st_in = "B" if cfg_p.get("strict_monotonic_promote") else "T"
                                ent = league.upsert_entry(hub.s, proj_t, {
                                    "division": div_t, "name": t["name"], "state": st_in,
                                    "value": mval, "job_id": jid, "regime": t.get("regime") or "",
                                    "champion": (not cfg_p.get("strict_monotonic_promote")),
                                    "note": f"auto-metric beat ({mval:g} vs {cval})",
                                }, actor="system")
                                league.closeout_job(hub.s, proj_t, jid, status="logged", note=f"auto-metric champ candidate {ent['id']} val={mval:g}", actor="system")
                                ingest_note = f" [CHAIN CHAMPION CANDIDATE: {ent['id']} {div_t}={mval:g} beats {cval}]"
                            else:
                                st_in = "U" if cfg_p.get("strict_monotonic_promote") else "T"
                                league.upsert_entry(hub.s, proj_t, {
                                    "division": div_t, "name": t["name"], "state": st_in,
                                    "value": mval, "job_id": jid, "regime": t.get("regime") or "",
                                    "champion": False, "note": f"auto-metric routine ({mval:g} vs champ {cval})",
                                }, actor="system")
                                league.closeout_job(hub.s, proj_t, jid, status="logged", note=f"auto-metric routine {div_t}={mval:g}", actor="system")
                                ingest_note = f" [AUTO_CLOSEOUT: {div_t}={mval:g} (no beat vs {cval})]"
                        except Exception as e:
                            ingest_note = f" [AUTO_METRIC_ERR: {str(e)[:120]}]"
                sig_only = league.is_signal_only(hub.s, proj_t)
                if (not sig_only) or is_champ_event or is_ingest_fail:
                    nudge = "" if ingest_note else league.closeout_nudge_line(hub.s, proj_t, jid, t["name"], failed=False)
                    msg = (f"[CHAIN DONE] #{t['id']} {t['name']} on {t['pool']} finished exit 0 "
                           f"(job {jid}, runs={runs_done}).{chain_note}{ingest_note}{nudge}")
                    _send_agents(hub, recips, msg, f"chain-done:{t['id']}:{jid}")
                events.append(("done", t["id"], jid))
        elif jstate == "preempted":
            # Preemption never loses a soak or chained job and never burns retry attempts.
            hub.s.x(
                "UPDATE chain_tasks SET state='queued', job_id=NULL, retry_after=NULL, last_error=?, updated_at=? "
                "WHERE id=?",
                (f"preempted ({jid}): auto-requeued", ts, t["id"]),
            )
            from . import league as _lg_p
            if not _lg_p.is_signal_only(hub.s, t.get("project")):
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
                from . import league
                ingest_note = ""
                proj_t = t.get("project")
                div_t = (t.get("division") or "").strip()
                is_pub_t = bool(t.get("is_publish_hook") or (t.get("agent") == "system" and str(t.get("name") or "").startswith("pub-")))
                if is_pub_t:
                    if proj_t and jid:
                        try:
                            league.closeout_job(hub.s, proj_t, jid, status="skipped", note=f"publish-hook {t['name']} failed ({reason})", actor="system")
                        except Exception:
                            pass
                    ingest_note = " [PUBLISH_HOOK_FAILED: auto_ingest=off]"
                elif proj_t and div_t and (t.get("auto_ingest") or t.get("receipt_path") or league.get_loop_config(hub.s, proj_t).get("host_auto_ingest")):
                    try:
                        ires = league.host_ingest_receipt(hub.s, proj_t, {
                            "division": div_t, "name": t["name"],
                            "receipt_path": t.get("receipt_path") or "",
                            "job_id": jid, "attest_id": t.get("attest_id") or "",
                            "regime": t.get("regime") or "",
                        }, actor="system")
                        if ires.get("poker_event"):
                            league.deliver_pending_pokes(hub, project=proj_t)
                        ingest_note = (
                            f" [HOST_INGEST: REJECTED [F] + BRINE {(ires.get('nogood') or {}).get('id', '')} "
                            f"({'; '.join(ires['reasons'][:2])})]"
                        )
                    except Exception as e:
                        ingest_note = f" [HOST_INGEST_ERR: {str(e)[:120]}]"
                nudge = "" if ingest_note else league.closeout_nudge_line(hub.s, proj_t, jid, t["name"], failed=True)
                msg = (f"[CHAIN FAILED] #{t['id']} {t['name']} on {t['pool']} failed after {attempts}/{max_att} "
                       f"attempts ({jstate}: {reason}, job {jid}). Use `sb chain retry {t['id']}` once fixed.{ingest_note}{nudge}")
                _send_agents(hub, recips, msg, f"chain-fail:{t['id']}:{jid}")
                events.append(("failed", t["id"], jid))
    return events


def dispatch(hub, only_pool=None):
    """Launch eligible queued chain tasks onto free cards/slots with per-pool single-flight lock + atomic SQLite CAS."""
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
        with _pool_lock(p["name"]):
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
                # Atomic SQLite CAS: claim queued -> dispatching BEFORE jobs.submit() so no concurrent dispatcher can double-submit!
                claim_ts = now()
                with hub.s.tx():
                    cas = hub.s.x(
                        "UPDATE chain_tasks SET state='dispatching', updated_at=? WHERE id=? AND state='queued'",
                        (claim_ts, t["id"]),
                    )
                    claimed = (cas.rowcount == 1)
                if not claimed:
                    continue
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
                    "division": t.get("division") or "",
                    "regime": t.get("regime") or "",
                    "receipt_path": t.get("receipt_path") or "",
                    "attest_id": t.get("attest_id") or "",
                    "launch_profile": t.get("launch_profile") or "",
                    "env": json.loads(t.get("env_json") or "{}"),
                    "liveness_check_s": int(t["liveness_check_s"]) if t.get("liveness_check_s") is not None else (15 if p["gpu_required"] else 0),
                    "eta_cap_hours": t.get("eta_cap_hours"),
                    "progress_regex": t.get("progress_regex") or "",
                    "fail_regex": t.get("fail_regex") or "",
                    "watch_children": bool(t.get("watch_children")),
                    "_host_publish_trigger": bool(t.get("is_publish_hook") or (t.get("agent") == "system" and t.get("attest_id"))),
                }
                try:
                    j = jobs.submit(hub, sub)
                except Exception as e:
                    hub.s.x(
                        "UPDATE chain_tasks SET state='queued', last_error=?, updated_at=? WHERE id=? AND state='dispatching'",
                        (f"submit error: {e}"[:240], now(), t["id"]),
                    )
                    continue
                if j["state"] not in ("running", "queued"):
                    hub.s.x(
                        "UPDATE chain_tasks SET state='queued', last_error=?, updated_at=? WHERE id=? AND state='dispatching'",
                        (f"not launched ({j['state']}): {j.get('reason') or ''}"[:240], now(), t["id"]),
                    )
                    continue
                ts = now()
                hub.s.x(
                    "UPDATE chain_tasks SET state='running', job_id=?, started_at=?, retry_after=NULL, "
                    "last_error=NULL, updated_at=? WHERE id=? AND state='dispatching'",
                    (j["id"], ts, ts, t["id"]),
                )
                from . import league as _lg_d
                if not _lg_d.is_signal_only(hub.s, t.get("project")):
                    tag = "SOAK" if t["soak"] else "TASK"
                    msg = (f"[CHAIN RUNNING {tag}] #{t['id']} {t['name']} -> job {j['id']} on {p['host']}"
                           + (f" ({chosen_uuid[:12]})" if chosen_uuid else "")
                           + f" (pool {p['name']}, state={j['state']}).")
                    _send_agents(hub, _recipients(hub, t, p), msg, f"chain-run:{t['id']}:{j['id']}")
                launched.append((t["id"], j["id"]))
                if not p["gpu_required"]:
                    break  # dispatch at most one CPU task per pool per tick to avoid burst oversubscription
    return launched


def _pool_queue_breakdown(hub, pool_name, *, short_max_hours=DEFAULT_SHORT_BACKFILL_MAX_HOURS):
    """Classify queued tasks on `pool_name` into runnable vs dependency/backoff-blocked and short (<=60m) backfill."""
    rows = [dict(r) for r in hub.s.q(
        "SELECT id, hours, after_id, after_job, retry_after, soak, priority FROM chain_tasks "
        "WHERE pool=? AND state='queued'",
        (pool_name,),
    )]
    runnable = 0
    waiting = 0
    hard_blocked = 0
    short_backfill = 0
    blockers = {}
    for t in rows:
        st, _ = _dep_status(hub, t)
        if st == "ready":
            runnable += 1
            if float(t.get("hours") or 0.0) <= float(short_max_hours):
                short_backfill += 1
        else:
            if st == "blocked":
                hard_blocked += 1
            else:
                waiting += 1
            key = (f"job:{t['after_job']}" if t.get("after_job")
                   else (f"chain:#{t['after_id']}" if t.get("after_id") is not None else "retry_backoff"))
            blockers[key] = blockers.get(key, 0) + 1
    return {
        "total_queued": len(rows),
        "runnable_queued": runnable,
        "blocked_queued": waiting + hard_blocked,
        "waiting_queued": waiting,
        "hard_blocked_queued": hard_blocked,
        "short_backfill_queued": short_backfill,
        "upstream_blockers": blockers,
    }


def check_alerts(hub):
    """Proactively message pool notify_agents on idle glass, blocked glass behind --after-job, or low runnable queue."""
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
        short_h = _short_max_hours(p)
        bd = _pool_queue_breakdown(hub, p["name"], short_max_hours=short_h)
        runnable_n = bd["runnable_queued"]
        blocked_n = bd["blocked_queued"]
        short_n = bd["short_backfill_queued"]
        running_n = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND state='running'", (p["name"],))["n"]
        soak_n = hub.s.one("SELECT COUNT(*) n FROM chain_tasks WHERE pool=? AND soak=1 AND state IN ('queued','running')",
                           (p["name"],))["n"]
        free_cards, total_cards = _host_gpu_slots(hub, cfg, p["host"]) if p["gpu_required"] else ([], 0)
        free_n = len(free_cards)
        catch_cap = _effective_catch_cap(p, total_cards)

        reason = None
        kind = None
        if p["gpu_required"] and runnable_n == 0 and blocked_n > 0 and free_n > catch_cap:
            kind = "BLOCKED_GLASS_ALERT"
            reason = f"blocked_glass:{free_n}/{total_cards}:blocked={blocked_n}:cap={catch_cap}"
        elif p["gpu_required"] and free_n > 0 and runnable_n == 0 and blocked_n == 0:
            kind = "IDLE_POOL_ALERT"
            reason = f"idle_gpus:{free_n}/{total_cards}"
        elif min_q > 0 and runnable_n < min_q and soak_n == 0:
            kind = "LOW_QUEUE_ALERT"
            reason = f"low_queue:runnable={runnable_n}<{min_q}:blocked={blocked_n}"
        if not reason:
            continue

        last_at = epoch(p["last_alert_at"])
        prev_r = p.get("last_alert_reason") or ""
        is_urgent = reason.startswith(("idle_gpus:", "blocked_glass:"))
        was_urgent = prev_r.startswith(("idle_gpus:", "blocked_glass:"))
        urgent_escalation = is_urgent and (not was_urgent or reason.split(":", 1)[0] != prev_r.split(":", 1)[0])
        if not urgent_escalation and last_at and (now_s - last_at) < cool:
            continue

        card_txt = f", free_gpus={free_n}/{total_cards} (catch_cap={catch_cap})" if p["gpu_required"] else ""
        blocker_txt = ""
        if bd["upstream_blockers"]:
            top_b = ", ".join(f"{k}x{v}" for k, v in sorted(bd["upstream_blockers"].items(), key=lambda kv: -kv[1])[:3])
            blocker_txt = f" [blockers: {top_b}]"
        if kind == "BLOCKED_GLASS_ALERT":
            hint = (f"Pool is gated behind upstream dependency with {free_n} idle GPU(s) > catch cap {catch_cap}. "
                    f"Enqueue p2 short (<= {int(round(short_h * 60))}m) runnable ablations now: "
                    f"`sb chain add --pool {p['name']} --name <ablation> --hours {short_h:g} --priority 50 "
                    f"--threads 4 --mem 16 --gpu 28 -- <cmd>`")
        else:
            hint = (f"Enqueue runnable follow-on or short (<= {int(round(short_h * 60))}m) backfill work with: "
                    f"`sb chain add --pool {p['name']} --name <name> --hours {short_h:g} --threads 4 --mem 16 --gpu 28 [--soak] -- <cmd>`")
        msg = (f"[{kind}] {p['name']} ({p['host']}): runnable_queued={runnable_n} (min={min_q}), "
               f"blocked_queued={blocked_n}, short_backfill={short_n}, running={running_n}{card_txt}{blocker_txt}. {hint}")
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


def status(hub, pool=None, include_all=False, project=None, restrict_league_project=None):
    """Live overview of pools (with runnable vs blocked queue depth, short backfill, and free/total GPUs) and tasks."""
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
        bd = _pool_queue_breakdown(hub, r["name"], short_max_hours=pv["short_backfill_max_hours"])
        pv["counts"] = counts
        pv["soaks"] = soaks
        pv["runnable_queued"] = bd["runnable_queued"]
        pv["blocked_queued"] = bd["blocked_queued"]
        pv["waiting_queued"] = bd["waiting_queued"]
        pv["hard_blocked_queued"] = bd["hard_blocked_queued"]
        pv["short_backfill_queued"] = bd["short_backfill_queued"]
        pv["upstream_blockers"] = bd["upstream_blockers"]
        glass_status = "OK"
        if r["gpu_required"]:
            free, total = _host_gpu_slots(hub, cfg, r["host"])
            catch_cap = _effective_catch_cap(r, total)
            pv["free_gpus"] = len(free)
            pv["total_gpus"] = total
            pv["free_cards"] = [c["label"] for c in free]
            pv["effective_catch_cap"] = catch_cap
            if bd["runnable_queued"] == 0 and bd["blocked_queued"] > 0 and len(free) > catch_cap:
                glass_status = "BLOCKED_GLASS"
            elif bd["runnable_queued"] == 0 and bd["blocked_queued"] == 0 and len(free) > 0:
                glass_status = "IDLE_POOL"
            elif pv["min_queue"] > 0 and bd["runnable_queued"] < pv["min_queue"] and soaks == 0:
                glass_status = "LOW_RUNNABLE_QUEUE"
        elif pv["min_queue"] > 0 and bd["runnable_queued"] < pv["min_queue"] and soaks == 0:
            glass_status = "LOW_RUNNABLE_QUEUE"
        pv["glass_status"] = glass_status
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
    from . import league
    brief_projects = []
    seen_p = set()
    if restrict_league_project:
        brief_projects.append(restrict_league_project)
    else:
        for p_cand in ([project] if project else []) + [t.get("project") for t in tasks]:
            if p_cand and p_cand not in seen_p:
                seen_p.add(p_cand)
                brief_projects.append(p_cand)
        if not brief_projects:
            for p in pools:
                for aid in p.get("notify_agents") or ():
                    ag = hub.s.agent(aid)
                    if ag and ag.get("project") and ag["project"] not in seen_p:
                        seen_p.add(ag["project"])
                        brief_projects.append(ag["project"])
    league_briefs = {}
    for bp in brief_projects:
        try:
            br = league.render_compact_brief(hub.s, bp, max_chars=850)
            if br:
                league_briefs[bp] = br
        except Exception:
            pass
    out = {"pools": pools, "tasks": tasks}
    if league_briefs:
        out["league_briefs"] = league_briefs
    return out


# Re-export counterfactual fractal branch search orchestrator from branches.py
run_branch_search = branches.run_branch_search
list_branch_searches = branches.list_searches
get_branch_search = branches.get_search
