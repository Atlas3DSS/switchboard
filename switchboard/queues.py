"""Canonical per-project work/compute queue.

Every project has one deterministic, hub-managed queue stored in SQLite (project_queue + project_queue_events)
and atomically mirrored to $STATE/queues/<project>.json for zero-lock external reads:
  - Worker agents deterministically enqueue work (`sb queue add ... --key DEDUPE_KEY`) and inspect state
    (`sb queue`, `--json`) instead of scattering ad-hoc markdown/chat lists.
  - Fleet managers and daemon keepers atomically claim the highest-priority unblocked item for a pool
    (`sb queue claim --pool POOL`), link `sb run` job IDs (`sb queue start <id> --job <jid>`), heartbeat
    leases, and record completion/failure (`sb queue done|fail <id>`).
  - Switchboard deterministically reconciles linked `sb jobs` on every fleet_tick() (updating running/done/failed,
    attaching archived log paths/summaries, re-queuing standing soaks) and releases expired `claimed` leases if a
    fleet manager runs out of tokens mid-claim — so queue state stays accurate with zero LLM babysitting.
"""
import json
import os
import re
import sqlite3
import time

from . import collar
from .store import STATE, epoch, iso_from_epoch, now, private_dir

G4_QUEUE_DB = os.environ.get("SB_EXTERNAL_QUEUE_DB") or None

POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
KIND_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,119}$")

STATES = ("queued", "claimed", "running", "paused", "done", "failed", "cancelled")
ACTIVE_STATES = frozenset({"queued", "claimed", "running", "paused"})
TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})
COMPUTE_KINDS = frozenset({"eval", "train", "training", "bench", "benchmark", "build", "soak"})
COMPUTE_KIND_TOKENS = ("eval", "train", "bench", "build")
MANUAL_POOLS = frozenset({"manual", "owner", "human", "review", "docs", "doc"})
ATTEST_ID_RX = re.compile(r"\Aatt-[0-9a-f]{8}\Z")
DEFAULT_LEASE_S = 1800  # 30m lease for a claimed item before auto-release if no live job_id is linked
MAX_LEASE_S = 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  key TEXT,
  title TEXT NOT NULL,
  pool TEXT NOT NULL DEFAULT 'any',
  kind TEXT NOT NULL DEFAULT 'command',
  priority INTEGER NOT NULL DEFAULT 50,
  state TEXT NOT NULL DEFAULT 'queued',
  work_item TEXT DEFAULT '',
  depends_on INTEGER,
  command TEXT DEFAULT '',
  cwd TEXT DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  resources_json TEXT NOT NULL DEFAULT '{}',
  soak INTEGER NOT NULL DEFAULT 0,
  max_runs INTEGER,
  runs_done INTEGER NOT NULL DEFAULT 0,
  requested_by TEXT DEFAULT '',
  claimed_by TEXT,
  claimed_at TEXT,
  lease_until TEXT,
  job_id TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  result_path TEXT DEFAULT '',
  result_summary TEXT DEFAULT '',
  last_error TEXT DEFAULT '',
  notes TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS project_queue_proj_key
  ON project_queue(project, key) WHERE key IS NOT NULL AND key <> '';
CREATE INDEX IF NOT EXISTS project_queue_order
  ON project_queue(project, state, priority, id);
CREATE INDEX IF NOT EXISTS project_queue_job
  ON project_queue(job_id) WHERE job_id IS NOT NULL AND job_id <> '';
CREATE TABLE IF NOT EXISTS project_queue_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  item_id INTEGER NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS project_queue_events_item ON project_queue_events(item_id, id);
CREATE INDEX IF NOT EXISTS project_queue_events_proj ON project_queue_events(project, id);
"""


def _state_root():
    return os.path.expanduser(os.environ.get("SB_STATE", STATE))


def snapshot_dir():
    d = os.path.join(_state_root(), "queues")
    private_dir(d)
    return d


def snapshot_path(project):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", (project or "unsorted").strip()) or "unsorted"
    return os.path.join(snapshot_dir(), f"{safe}.json")


def init(store):
    """Create canonical project_queue tables and indexes idempotently."""
    with store.lock:
        store.db.executescript(SCHEMA)
        cols = {r[1] for r in store.db.execute("PRAGMA table_info(project_queue)")}
        if "review_after" not in cols:
            store.db.execute("ALTER TABLE project_queue ADD COLUMN review_after TEXT")


def _jobj(raw):
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _clean_pool(pool):
    p = (pool or "any").strip()
    if not POOL_RE.match(p):
        raise ValueError("pool must be 1..40 chars of letters, digits, . _ -")
    return p


def _clean_kind(kind):
    k = (kind or "command").strip()
    if not KIND_RE.match(k):
        raise ValueError("kind must be 1..40 chars of letters, digits, . _ -")
    return k


def _clean_key(key):
    if key is None:
        return None
    k = str(key).strip()
    if not k:
        return None
    if not KEY_RE.match(k):
        raise ValueError("key must be 1..120 chars of letters, digits, . _ : / @ -")
    return k


def _clean_priority(pri, default=50):
    if pri is None or pri == "":
        return default
    v = int(pri)
    if not (1 <= v <= 100):
        raise ValueError("priority must be 1..100 (lower = higher priority)")
    return v


def _clean_resources(res):
    if not res:
        return {}
    if isinstance(res, str):
        res = json.loads(res)
    if not isinstance(res, dict):
        raise ValueError("resources must be a JSON object")
    out = {}
    for k in ("threads", "mem_gib", "gpu_gib", "hours", "host", "lane", "gpu_uuid"):
        if k in res and res[k] is not None and res[k] != "":
            out[k] = res[k]
    return out


def _clean_payload(payload):
    if not payload:
        return {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    return payload


def _dep_status(store, dep_id):
    """Return (blocked: bool, reason: str) for depends_on item ID."""
    if not dep_id:
        return False, ""
    d = store.one("SELECT id, title, state FROM project_queue WHERE id=?", (int(dep_id),))
    if not d:
        return False, ""
    if d["state"] == "done":
        return False, ""
    return True, f"waiting on #{d['id']} ({d['state']})"


def _item_view(store, r, dep_map=None):
    dep_id = r["depends_on"]
    blocked, dep_reason = False, ""
    if dep_id:
        if dep_map is not None and dep_id in dep_map:
            ds = dep_map[dep_id]
            if ds != "done":
                blocked, dep_reason = True, f"waiting on #{dep_id} ({ds})"
        else:
            blocked, dep_reason = _dep_status(store, dep_id)
    effective = "blocked" if (r["state"] == "queued" and blocked) else r["state"]
    return {
        "id": r["id"],
        "project": r["project"],
        "key": r["key"] or None,
        "title": r["title"],
        "pool": r["pool"],
        "kind": r["kind"],
        "priority": int(r["priority"]),
        "state": r["state"],
        "effective_state": effective,
        "blocked": blocked,
        "dep_reason": dep_reason,
        "work_item": r["work_item"] or "",
        "depends_on": dep_id,
        "command": r["command"] or "",
        "cwd": r["cwd"] or "",
        "payload": _jobj(r["payload_json"]),
        "resources": _jobj(r["resources_json"]),
        "soak": bool(r["soak"]),
        "max_runs": r["max_runs"],
        "runs_done": int(r["runs_done"] or 0),
        "requested_by": r["requested_by"] or "",
        "claimed_by": r["claimed_by"] or None,
        "claimed_at": r["claimed_at"] or None,
        "lease_until": r["lease_until"] or None,
        "job_id": r["job_id"] or None,
        "attempts": int(r["attempts"] or 0),
        "max_attempts": int(r["max_attempts"] or 3),
        "result_path": r["result_path"] or "",
        "result_summary": r["result_summary"] or "",
        "last_error": r["last_error"] or "",
        "notes": r["notes"] or "",
        "review_after": r["review_after"] if "review_after" in r.keys() else None,
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
    }


def _log_event(store, project, item_id, actor, action, detail=""):
    store.x(
        "INSERT INTO project_queue_events(project,item_id,actor,action,detail,created_at) VALUES(?,?,?,?,?,?)",
        (project, int(item_id), (actor or "system")[:80], action, (detail or "")[:400], now()),
    )


def _write_snapshot(store, project):
    """Atomically write read-only canonical snapshot to $STATE/queues/<project>.json."""
    try:
        doc = list_queue(store, project, include_all=True, limit=500, include_events=40)
        p = snapshot_path(project)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        return p
    except OSError:
        return None


def _require_item(store, project, item_id):
    r = store.one("SELECT * FROM project_queue WHERE id=? AND project=?", (int(item_id), project))
    if not r:
        raise LookupError(f"queue item #{item_id} not found on project {project!r}")
    return r


def summary_by_project(store):
    """Fast per-project counts for /api/overview: {project: {queued, claimed, running, blocked, paused, failed, active}}."""
    init(store)
    rows = store.q("SELECT id, project, state, depends_on FROM project_queue WHERE state IN ('queued','claimed','running','paused','failed')")
    dep_ids = {r["depends_on"] for r in rows if r["depends_on"]}
    dep_states = {}
    if dep_ids:
        qs = ",".join("?" for _ in dep_ids)
        for d in store.q(f"SELECT id, state FROM project_queue WHERE id IN ({qs})", tuple(dep_ids)):
            dep_states[d["id"]] = d["state"]
    out = {}
    for r in rows:
        p = r["project"]
        c = out.setdefault(p, {"queued": 0, "claimed": 0, "running": 0, "blocked": 0, "paused": 0, "failed": 0, "active": 0})
        st = r["state"]
        if st == "queued" and r["depends_on"] and dep_states.get(r["depends_on"], "done") != "done":
            c["blocked"] += 1
            c["active"] += 1
        elif st in c:
            c[st] += 1
            if st in ("queued", "claimed", "running", "paused"):
                c["active"] += 1
    return out


def brief_summary(store, project, limit=4):
    """One-line/short summary of a project's canonical queue for handoff/autoclear briefs."""
    init(store)
    rows = store.q(
        "SELECT id, state, priority, pool, title, claimed_by, job_id FROM project_queue "
        "WHERE project=? AND state IN ('running','claimed','queued','paused') "
        "ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'claimed' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END, "
        "priority ASC, id ASC",
        (project,),
    )
    if not rows:
        return ""
    counts = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    parts = [f"{counts[k]} {k}" for k in ("running", "claimed", "queued", "paused") if counts.get(k)]
    top = []
    for r in rows[:limit]:
        who = f" ({r['claimed_by']})" if r["claimed_by"] else ""
        jid = f" [{r['job_id']}]" if r["job_id"] else ""
        top.append(f"#{r['id']} p{r['priority']} {r['state']} [{r['pool']}] {r['title'][:60]}{who}{jid}")
    return f"Canonical project queue ({', '.join(parts)}; run `sb queue` for full state): " + "; ".join(top)


def list_queue(store, project, pool=None, state=None, include_all=False, limit=200, include_events=30):
    """Canonical project queue view: counts, pools, ordered items, recent audit events, snapshot path."""
    init(store)
    all_rows = store.q("SELECT * FROM project_queue WHERE project=?", (project,))
    dep_map = {r["id"]: r["state"] for r in all_rows}
    counts = {"queued": 0, "claimed": 0, "running": 0, "blocked": 0, "paused": 0, "done": 0, "failed": 0, "cancelled": 0, "active": 0}
    pools = {}
    views = []
    for r in all_rows:
        v = _item_view(store, r, dep_map)
        eff = v["effective_state"]
        counts[eff] = counts.get(eff, 0) + 1
        if v["state"] in ACTIVE_STATES:
            counts["active"] += 1
        pc = pools.setdefault(v["pool"], {"pool": v["pool"], "queued": 0, "claimed": 0, "running": 0, "blocked": 0, "paused": 0, "done": 0, "failed": 0})
        if eff in pc:
            pc[eff] += 1
        views.append(v)

    # Filter for returned items
    filtered = views
    if pool:
        filtered = [v for v in filtered if v["pool"] == pool]
    if state:
        if state == "active":
            filtered = [v for v in filtered if v["state"] in ACTIVE_STATES]
        elif state == "blocked":
            filtered = [v for v in filtered if v["effective_state"] == "blocked"]
        else:
            filtered = [v for v in filtered if v["state"] == state]
    elif not include_all:
        active = [v for v in filtered if v["state"] in ACTIVE_STATES]
        term = sorted([v for v in filtered if v["state"] in TERMINAL_STATES],
                      key=lambda x: x.get("finished_at") or x.get("updated_at") or "", reverse=True)[:25]
        filtered = active + term

    rank = {"running": 0, "claimed": 1, "queued": 2, "blocked": 3, "paused": 4, "failed": 5, "done": 6, "cancelled": 7}
    filtered.sort(key=lambda v: (
        rank.get(v["effective_state"], 9),
        v["priority"] if v["state"] in ACTIVE_STATES else 0,
        v["id"] if v["state"] in ACTIVE_STATES else -v["id"],
    ))
    filtered = filtered[:max(1, min(int(limit or 200), 1000))]

    evs = []
    if include_events:
        evs = [dict(e) for e in store.q(
            "SELECT * FROM project_queue_events WHERE project=? ORDER BY id DESC LIMIT ?",
            (project, int(include_events)),
        )]

    return {
        "project": project,
        "counts": counts,
        "pools": sorted(pools.values(), key=lambda x: x["pool"]),
        "items": filtered,
        "recent_events": evs,
        "snapshot_path": snapshot_path(project),
        "updated_at": now(),
    }


def show(store, project, item_id):
    """Single canonical queue item with its full audit trail."""
    init(store)
    r = _require_item(store, project, item_id)
    v = _item_view(store, r)
    v["events"] = [dict(e) for e in store.q(
        "SELECT * FROM project_queue_events WHERE item_id=? ORDER BY id DESC LIMIT 100", (int(item_id),))]
    return v


def enqueue(store, project, b, actor="owner"):
    """Deterministically add an item to project's canonical queue. Idempotent on `key` for active items."""
    collar.check_egress(store, actor, "queue", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
    init(store)
    title = (b.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    pool = _clean_pool(b.get("pool"))
    kind = _clean_kind(b.get("kind"))
    key = _clean_key(b.get("key"))
    soak = 1 if b.get("soak") else 0
    priority = _clean_priority(b.get("priority"), 90 if soak else 50)
    work_item = str(b.get("work_item") or "").strip()[:40]
    depends_on = int(b["depends_on"]) if b.get("depends_on") not in (None, "") else None
    if depends_on is not None:
        dep = store.one("SELECT id, project FROM project_queue WHERE id=?", (depends_on,))
        if not dep or dep["project"] != project:
            raise LookupError(f"depends_on #{depends_on} not found on project {project!r}")
    command = (b.get("command") or "").strip()
    if not command and isinstance(b.get("argv"), list) and b["argv"]:
        import shlex
        command = " ".join(shlex.quote(str(x)) for x in b["argv"])
    cwd = (b.get("cwd") or "").strip()
    payload = _clean_payload(b.get("payload"))
    resources = _clean_resources(b.get("resources"))
    max_runs = int(b["max_runs"]) if b.get("max_runs") not in (None, "") else None
    max_attempts = max(1, min(int(b.get("max_attempts") or 3), 20))
    notes = (b.get("notes") or "").strip()[:2000]
    from . import orphans
    review_after = orphans.parse_review_after(b.get("review_after")) if "review_after" in b else None
    requested_by = (b.get("requested_by") or actor or "owner").strip()[:80]
    initial_state = "paused" if b.get("paused") else "queued"
    ts = now()

    with collar._COLLAR_LOCK:
        collar.check_egress(store, actor, "queue", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
        with store.tx():
            if key:
                existing = store.one("SELECT * FROM project_queue WHERE project=? AND key=?", (project, key))
                if existing:
                    if existing["state"] in ACTIVE_STATES:
                        v = _item_view(store, existing)
                        v["deduped"] = True
                        return v
                    # Re-enqueueing a previously terminal key resets it deterministically in place so key uniqueness holds
                    store.db.execute(
                        """UPDATE project_queue SET title=?, pool=?, kind=?, priority=?, state=?, work_item=?,
                           depends_on=?, command=?, cwd=?, payload_json=?, resources_json=?, soak=?, max_runs=?,
                           requested_by=?, claimed_by=NULL, claimed_at=NULL, lease_until=NULL, job_id=NULL,
                           attempts=0, max_attempts=?, result_path='', result_summary='', last_error='',
                           notes=?, review_after=?, updated_at=?, started_at=NULL, finished_at=NULL
                           WHERE id=?""",
                        (title, pool, kind, priority, initial_state, work_item, depends_on, command, cwd,
                         json.dumps(payload, ensure_ascii=False), json.dumps(resources, ensure_ascii=False),
                         soak, max_runs, requested_by, max_attempts, notes, review_after, ts, existing["id"]),
                    )
                    _log_event(store, project, existing["id"], actor, "re_enqueued", f"key={key} pool={pool} p{priority}")
                    iid = existing["id"]
                    re_enq = True
                else:
                    re_enq = False
            else:
                re_enq = False
            if not re_enq:
                cur = store.db.execute(
                    """INSERT INTO project_queue(project,key,title,pool,kind,priority,state,work_item,depends_on,
                       command,cwd,payload_json,resources_json,soak,max_runs,runs_done,requested_by,attempts,
                       max_attempts,notes,review_after,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,0,?,?,?,?,?)""",
                    (project, key, title, pool, kind, priority, initial_state, work_item, depends_on,
                     command, cwd, json.dumps(payload, ensure_ascii=False), json.dumps(resources, ensure_ascii=False),
                     soak, max_runs, requested_by, max_attempts, notes, review_after, ts, ts),
                )
                iid = cur.lastrowid
                _log_event(store, project, iid, actor, "enqueued", f"pool={pool} p{priority} kind={kind}" + (f" key={key}" if key else ""))
    _write_snapshot(store, project)
    v = _item_view(store, store.one("SELECT * FROM project_queue WHERE id=?", (iid,)))
    v["deduped"] = False
    return v


def _runnable_candidates(store, project, pool=None, kind=None, max_priority=None, item_id=None):
    sql = "SELECT * FROM project_queue WHERE project=? AND state='queued'"
    args = [project]
    if item_id is not None:
        sql += " AND id=?"
        args.append(int(item_id))
    if pool and pool != "any":
        sql += " AND (pool=? OR pool='any')"
        args.append(pool)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    if max_priority is not None:
        sql += " AND priority<=?"
        args.append(int(max_priority))
    sql += " ORDER BY priority ASC, id ASC"
    rows = store.q(sql, tuple(args))
    out = []
    for r in rows:
        blocked, _ = _dep_status(store, r["depends_on"])
        if not blocked:
            out.append(r)
    return out


def peek_next(store, project, pool=None, kind=None, max_priority=None):
    """Return the highest-priority unblocked queued item without claiming it, or None."""
    init(store)
    cands = _runnable_candidates(store, project, pool=pool, kind=kind, max_priority=max_priority)
    return _item_view(store, cands[0]) if cands else None


def claim(store, project, actor, pool=None, kind=None, max_priority=None, item_id=None, lease_s=DEFAULT_LEASE_S):
    """Atomically claim the next runnable queued item for a fleet manager/keeper; returns item or None."""
    collar.check_egress(store, actor, "queue", byte_len=0)
    init(store)
    claimer = (actor or "").strip()
    if not claimer:
        raise ValueError("claimed_by actor is required")
    lease_s = max(60, min(int(lease_s or DEFAULT_LEASE_S), MAX_LEASE_S))
    from . import inbox
    if inbox.dispatch_paused(store, project=project, agent=claimer):
        return None
    with collar._COLLAR_LOCK:
        collar.check_egress(store, actor, "queue", byte_len=0)
        with store.tx():
            cands = _runnable_candidates(store, project, pool=pool, kind=kind, max_priority=max_priority, item_id=item_id)
            if not cands:
                return None
            row = cands[0]
            ts = now()
            until = iso_from_epoch(time.time() + lease_s)
            cur = store.db.execute(
                """UPDATE project_queue
                   SET state='claimed', claimed_by=?, claimed_at=?, lease_until=?, attempts=attempts+1, updated_at=?
                   WHERE id=? AND state='queued'""",
                (claimer[:80], ts, until, ts, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            iid = row["id"]
            _log_event(store, project, iid, claimer, "claimed", f"pool={pool or row['pool']} lease_s={lease_s}")
    _write_snapshot(store, project)
    return _item_view(store, store.one("SELECT * FROM project_queue WHERE id=?", (iid,)))


def update_item(store, project, item_id, b, actor="owner"):
    """Update editable fields on a queue item (priority, pool, title, command, work_item, job_id, notes, etc.)."""
    collar.check_egress(store, actor, "queue", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
    init(store)
    cur = _require_item(store, project, item_id)
    cols, args, changes = [], [], []
    if "title" in b and b["title"] is not None:
        t = str(b["title"]).strip()
        if not t:
            raise ValueError("title cannot be empty")
        cols.append("title=?"); args.append(t); changes.append("title")
    if "pool" in b and b["pool"] is not None:
        p = _clean_pool(b["pool"])
        cols.append("pool=?"); args.append(p); changes.append(f"pool={p}")
    if "kind" in b and b["kind"] is not None:
        k = _clean_kind(b["kind"])
        cols.append("kind=?"); args.append(k); changes.append(f"kind={k}")
    if "priority" in b and b["priority"] is not None:
        pri = _clean_priority(b["priority"])
        cols.append("priority=?"); args.append(pri); changes.append(f"p{pri}")
    if "work_item" in b and b["work_item"] is not None:
        w = str(b["work_item"]).strip()[:40]
        cols.append("work_item=?"); args.append(w); changes.append(f"work={w}")
    if "depends_on" in b:
        dep = int(b["depends_on"]) if b["depends_on"] not in (None, "", 0) else None
        if dep == int(item_id):
            raise ValueError("item cannot depend on itself")
        if dep is not None:
            drow = store.one("SELECT id, project FROM project_queue WHERE id=?", (dep,))
            if not drow or drow["project"] != project:
                raise LookupError(f"depends_on #{dep} not found on project {project!r}")
        cols.append("depends_on=?"); args.append(dep); changes.append(f"depends_on={dep}")
    if "command" in b and b["command"] is not None:
        cols.append("command=?"); args.append(str(b["command"]).strip()); changes.append("command")
    if "cwd" in b and b["cwd"] is not None:
        cols.append("cwd=?"); args.append(str(b["cwd"]).strip()); changes.append("cwd")
    if "payload" in b and b["payload"] is not None:
        cols.append("payload_json=?"); args.append(json.dumps(_clean_payload(b["payload"]), ensure_ascii=False)); changes.append("payload")
    if "resources" in b and b["resources"] is not None:
        cols.append("resources_json=?"); args.append(json.dumps(_clean_resources(b["resources"]), ensure_ascii=False)); changes.append("resources")
    if "job_id" in b:
        jid = (str(b["job_id"]).strip() or None) if b["job_id"] is not None else None
        cols.append("job_id=?"); args.append(jid); changes.append(f"job={jid}")
    if "soak" in b and b["soak"] is not None:
        cols.append("soak=?"); args.append(1 if b["soak"] else 0); changes.append(f"soak={bool(b['soak'])}")
    if "max_runs" in b:
        mr = int(b["max_runs"]) if b["max_runs"] not in (None, "") else None
        cols.append("max_runs=?"); args.append(mr); changes.append(f"max_runs={mr}")
    if "result_path" in b and b["result_path"] is not None:
        cols.append("result_path=?"); args.append(str(b["result_path"]).strip()[:500]); changes.append("result_path")
    if "result_summary" in b and b["result_summary"] is not None:
        cols.append("result_summary=?"); args.append(str(b["result_summary"]).strip()[:1000]); changes.append("result_summary")
    if "last_error" in b and b["last_error"] is not None:
        cols.append("last_error=?"); args.append(str(b["last_error"]).strip()[:1000]); changes.append("last_error")
    if "notes" in b and b["notes"] is not None:
        note = str(b["notes"]).strip()[:2000]
        if b.get("append_note") and cur["notes"]:
            note = (cur["notes"] + "\n" + note)[:2000]
        cols.append("notes=?"); args.append(note); changes.append("notes")
    if "review_after" in b:
        from . import orphans
        rev = orphans.parse_review_after(b["review_after"])
        cols.append("review_after=?"); args.append(rev); changes.append(f"review_after={rev or 'clear'}")
    if not cols:
        return _item_view(store, cur)
    with collar._COLLAR_LOCK:
        collar.check_egress(store, actor, "queue", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
        cols.append("updated_at=?"); args.append(now())
        args.append(int(item_id))
        with store.tx():
            store.x(f"UPDATE project_queue SET {', '.join(cols)} WHERE id=?", tuple(args))
            _log_event(store, project, item_id, actor, "updated", ", ".join(changes))
    _write_snapshot(store, project)
    return _item_view(store, store.one("SELECT * FROM project_queue WHERE id=?", (int(item_id),)))


def _is_compute_item(cur):
    """True when `cur` is a compute queue item (eval/train/bench/build on a non-manual pool) subject to the done gate."""
    pool = (cur.get("pool") or "").strip().lower()
    if pool in MANUAL_POOLS:
        return False
    kind = (cur.get("kind") or "").strip().lower()
    return (kind in COMPUTE_KINDS) or any(tok in kind for tok in COMPUTE_KIND_TOKENS)


def _latest_retry_epoch(store, item_id):
    row = store.one(
        "SELECT created_at FROM project_queue_events WHERE item_id=? AND action='retried' ORDER BY id DESC LIMIT 1",
        (int(item_id),),
    )
    return epoch(row["created_at"]) if row and row.get("created_at") else 0.0


def _verify_passing_job(store, project, cur, b, retry_ep):
    """Path (a) for closing compute queue items: verify a linked sb job finished with exit_code == 0 (post-retry)."""
    jid = (str(b.get("job_id") or "").strip() or (cur.get("job_id") or "").strip())
    if not jid:
        return None, "no linked sb job_id"
    try:
        j = store.one("SELECT id, project, state, exit_code, finished_at FROM jobs WHERE id=?", (jid,))
    except Exception:
        j = None
    if not j:
        return None, f"linked job {jid!r} not found in hub jobs table"
    jproj = (j.get("project") or "").strip()
    if jproj and project and jproj != project and jproj != "switchboard":
        return None, f"linked job {jid!r} belongs to project {jproj!r}, not {project!r}"
    if j.get("state") not in ("finished", "done"):
        return None, f"linked job {jid!r} is in state {j.get('state')!r}, not finished"
    if j.get("exit_code") != 0:
        return None, f"linked job {jid!r} exit_code={j.get('exit_code')!r} (must be 0)"
    if retry_ep > 0:
        fin_ep = epoch(j.get("finished_at"))
        if not fin_ep or fin_ep < retry_ep:
            return None, f"linked job {jid!r} finished before retry (stale pre-retry job cannot close retried item)"
    return j, None


def _verify_manual_reconcile(store, project, b, cur):
    """Path (b) for closing compute queue items: explicit --force-manual-reconcile + valid attest + existing result path."""
    from . import claims, spawner

    att_id = str(b.get("attest") or b.get("attest_id") or "").strip()
    if not att_id or not ATTEST_ID_RX.match(att_id):
        raise PermissionError(
            "manual reconcile refused (fail-closed): --force-manual-reconcile requires a valid --attest att-xxxxxxxx receipt"
        )
    try:
        arow = store.one("SELECT id, agent, project, at, claim, ok, checks, failed FROM attests WHERE id=?", (att_id,))
    except Exception:
        arow = None
    if not arow:
        raise PermissionError(f"manual reconcile refused: attest receipt {att_id!r} not found in hub ledger")
    if not arow["ok"] or int(arow["failed"] or 0) > 0:
        raise PermissionError(
            f"manual reconcile refused: attest receipt {att_id!r} did not pass (ok={arow['ok']}, failed={arow['failed']})"
        )
    aproj = (arow.get("project") or "").strip()
    if aproj and project and aproj != project and aproj != "switchboard":
        raise PermissionError(
            f"manual reconcile refused: attest receipt {att_id!r} belongs to project {aproj!r}, not {project!r}"
        )
    age = epoch(now()) - epoch(arow.get("at"))
    if age > claims.RECEIPT_S:
        raise PermissionError(
            f"manual reconcile refused: attest receipt {att_id!r} expired ({int(age)}s > {claims.RECEIPT_S}s)"
        )

    rpath = (b.get("result_path") or cur.get("result_path") or "").strip()
    if not rpath:
        raise PermissionError(
            "manual reconcile refused (fail-closed): --force-manual-reconcile requires an existing --result / --result-path artifact"
        )
    full = os.path.abspath(os.path.expanduser(rpath))
    if os.path.isfile(full):
        if os.path.getsize(full) <= 0:
            raise PermissionError(f"manual reconcile refused: result file is empty ({full})")
        if full.lower().endswith(".json"):
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    raw_txt = f.read(1024 * 1024)
                sem = spawner.inspect_semantic_output(raw_txt)
                if not sem["ok"]:
                    raise PermissionError(
                        f"manual reconcile refused: result artifact {full} reports semantic failure "
                        f"status={sem['semantic_status']!r}: {sem['error']}"
                    )
            except PermissionError:
                raise
            except OSError as e:
                raise PermissionError(f"manual reconcile refused: cannot read result file {full}: {e}") from e
    elif os.path.isdir(full):
        has_nonempty = False
        for root_d, _dirs, files in os.walk(full):
            for fn in files:
                try:
                    if os.path.getsize(os.path.join(root_d, fn)) > 0:
                        has_nonempty = True
                        break
                except OSError:
                    pass
            if has_nonempty:
                break
        if not has_nonempty:
            raise PermissionError(f"manual reconcile refused: result directory has no non-empty files ({full})")
    else:
        raise PermissionError(f"manual reconcile refused: result path does not exist on disk ({rpath!r})")
    return {"attest_id": att_id, "result_path": full}


def transition(store, project, item_id, action, b=None, actor="owner"):
    """Deterministic state transitions: start | heartbeat | done | fail | cancel | pause | resume | release | retry."""
    blen = len(json.dumps(b or {}, default=str).encode("utf-8"))
    init(store)
    b = b or {}
    with collar._COLLAR_LOCK:
        collar.check_egress(store, actor, "queue", byte_len=blen)
        with store.tx():
            cur = _require_item(store, project, item_id)
            st = cur["state"]
            ts = now()
            note = (b.get("note") or b.get("reason") or "").strip()[:500]

            if action == "start":
                if st not in ("queued", "claimed", "running"):
                    raise ValueError(f"cannot start item #{item_id} from state {st!r}")
                by = (b.get("claimed_by") or cur["claimed_by"] or actor or "system").strip()[:80]
                jid = (str(b["job_id"]).strip() or None) if b.get("job_id") is not None else cur["job_id"]
                lease_s = max(60, min(int(b.get("lease_s") or DEFAULT_LEASE_S), MAX_LEASE_S))
                until = iso_from_epoch(time.time() + lease_s)
                inc = 1 if st == "queued" else 0
                store.x(
                    """UPDATE project_queue SET state='running', claimed_by=?, claimed_at=COALESCE(claimed_at,?),
                       lease_until=?, job_id=?, attempts=attempts+?, started_at=COALESCE(started_at,?),
                       finished_at=NULL, last_error='', updated_at=? WHERE id=?""",
                    (by, ts, until, jid, inc, ts, ts, int(item_id)),
                )
                _log_event(store, project, item_id, actor, "started", (f"job={jid} " if jid else "") + note)

            elif action == "heartbeat":
                if st not in ("claimed", "running"):
                    raise ValueError(f"cannot heartbeat item #{item_id} in state {st!r}")
                lease_s = max(60, min(int(b.get("lease_s") or DEFAULT_LEASE_S), MAX_LEASE_S))
                until = iso_from_epoch(time.time() + lease_s)
                jid = (str(b["job_id"]).strip() or None) if b.get("job_id") is not None else cur["job_id"]
                summary = (b.get("summary") or "").strip()[:1000]
                if summary:
                    store.x("UPDATE project_queue SET lease_until=?, job_id=?, result_summary=?, updated_at=? WHERE id=?",
                            (until, jid, summary, ts, int(item_id)))
                else:
                    store.x("UPDATE project_queue SET lease_until=?, job_id=?, updated_at=? WHERE id=?",
                            (until, jid, ts, int(item_id)))
                if note or summary:
                    _log_event(store, project, item_id, actor, "heartbeat", note or summary)

            elif action == "done":
                if st not in ("claimed", "running", "queued"):
                    raise ValueError(f"cannot mark item #{item_id} done from state {st!r}")
                retry_ep = _latest_retry_epoch(store, item_id)
                pool_low = (cur.get("pool") or "").strip().lower()
                compute_gated = _is_compute_item(cur)
                retry_bypass_gated = (
                    retry_ep > 0 and st == "queued" and int(cur["attempts"] or 0) == 0 and pool_low not in MANUAL_POOLS
                )
                verified_jid = cur["job_id"]
                reconcile_tag = ""
                rpath = (b.get("result_path") or cur["result_path"] or "").strip()[:500]
                if compute_gated or retry_bypass_gated:
                    job_ok, job_err = _verify_passing_job(store, project, cur, b, retry_ep)
                    if job_ok is not None:
                        verified_jid = job_ok["id"]
                    elif bool(b.get("force_manual_reconcile")):
                        man = _verify_manual_reconcile(store, project, b, cur)
                        rpath = man["result_path"][:500]
                        reconcile_tag = f"[manual-reconcile {man['attest_id']}] "
                    else:
                        why_gate = (
                            "retried item has 0 new runs (retry->done bypass refused)"
                            if (retry_bypass_gated and not compute_gated)
                            else f"compute item kind={cur['kind']!r} on pool={cur['pool']!r} (state={st}, attempts={cur['attempts']}, {job_err})"
                        )
                        raise PermissionError(
                            f"queue done refused for #{item_id}: {why_gate}. "
                            "Require either (a) a linked sb job finished with exit_code==0, or "
                            "(b) --force-manual-reconcile with valid --attest att-xxxxxxxx and existing --result PATH."
                        )
                runs = int(cur["runs_done"] or 0) + 1
                rsumm = (b.get("summary") or b.get("result_summary") or note or cur["result_summary"] or "").strip()[:1000]
                if cur["soak"] and (cur["max_runs"] is None or runs < int(cur["max_runs"])):
                    store.x(
                        """UPDATE project_queue SET state='queued', runs_done=?, claimed_by=NULL, claimed_at=NULL,
                           lease_until=NULL, job_id=NULL, attempts=0, result_path=?, result_summary=?, last_error='',
                           started_at=NULL, finished_at=?, updated_at=? WHERE id=?""",
                        (runs, rpath, rsumm, ts, ts, int(item_id)),
                    )
                    _log_event(store, project, item_id, actor, "soak_requeued", f"{reconcile_tag}run {runs} done; {rsumm}"[:400])
                else:
                    store.x(
                        """UPDATE project_queue SET state='done', runs_done=?, lease_until=NULL, job_id=?, result_path=?,
                           result_summary=?, last_error='', finished_at=?, updated_at=? WHERE id=?""",
                        (runs, verified_jid, rpath, rsumm, ts, ts, int(item_id)),
                    )
                    _log_event(store, project, item_id, actor, "done", (reconcile_tag + (rsumm or rpath))[:500])

            elif action == "fail":
                if st not in ("claimed", "running", "queued"):
                    raise ValueError(f"cannot fail item #{item_id} from state {st!r}")
                err = (b.get("error") or note or "failed").strip()[:1000]
                requeue = bool(b.get("requeue")) and int(cur["attempts"] or 0) < int(cur["max_attempts"] or 3)
                if requeue:
                    store.x(
                        """UPDATE project_queue SET state='queued', claimed_by=NULL, claimed_at=NULL, lease_until=NULL,
                           job_id=NULL, last_error=?, updated_at=? WHERE id=?""",
                        (err, ts, int(item_id)),
                    )
                    _log_event(store, project, item_id, actor, "requeued_after_fail", err)
                else:
                    store.x(
                        """UPDATE project_queue SET state='failed', lease_until=NULL, last_error=?, finished_at=?,
                           updated_at=? WHERE id=?""",
                        (err, ts, ts, int(item_id)),
                    )
                    _log_event(store, project, item_id, actor, "failed", err)

            elif action == "release":
                if st not in ("claimed", "running"):
                    raise ValueError(f"cannot release item #{item_id} from state {st!r}")
                store.x(
                    """UPDATE project_queue SET state='queued', claimed_by=NULL, claimed_at=NULL, lease_until=NULL,
                       job_id=NULL, updated_at=? WHERE id=?""",
                    (ts, int(item_id)),
                )
                _log_event(store, project, item_id, actor, "released", note or "returned to queued")

            elif action == "pause":
                if st in TERMINAL_STATES:
                    raise ValueError(f"cannot pause terminal item #{item_id} ({st})")
                if "review_after" in b:
                    from . import orphans
                    rev = orphans.parse_review_after(b["review_after"])
                    store.x("UPDATE project_queue SET state='paused', review_after=?, updated_at=? WHERE id=?", (rev, ts, int(item_id)))
                    _log_event(store, project, item_id, actor, "paused", (note + (f" [review {rev[:10]}]" if rev else "")).strip())
                else:
                    store.x("UPDATE project_queue SET state='paused', updated_at=? WHERE id=?", (ts, int(item_id)))
                    _log_event(store, project, item_id, actor, "paused", note)

            elif action == "resume":
                if st != "paused":
                    raise ValueError(f"item #{item_id} is not paused ({st})")
                next_st = "running" if cur["job_id"] else "queued"
                store.x("UPDATE project_queue SET state=?, review_after=NULL, updated_at=? WHERE id=?", (next_st, ts, int(item_id)))
                _log_event(store, project, item_id, actor, "resumed", f"-> {next_st}" + (f" ({note})" if note else ""))

            elif action == "cancel":
                if st == "cancelled":
                    return _item_view(store, cur)
                store.x(
                    "UPDATE project_queue SET state='cancelled', review_after=NULL, lease_until=NULL, finished_at=?, last_error=?, updated_at=? WHERE id=?",
                    (ts, note or cur["last_error"] or "", ts, int(item_id)),
                )
                _log_event(store, project, item_id, actor, "cancelled", note)

            elif action == "retry":
                if st not in ("failed", "cancelled", "done", "paused"):
                    raise ValueError(f"cannot retry item #{item_id} in state {st!r}")
                store.x(
                    """UPDATE project_queue SET state='queued', claimed_by=NULL, claimed_at=NULL, lease_until=NULL,
                       job_id=NULL, attempts=0, last_error='', started_at=NULL, finished_at=NULL, updated_at=? WHERE id=?""",
                    (ts, int(item_id)),
                )
                _log_event(store, project, item_id, actor, "retried", note or f"from {st}")

            else:
                raise ValueError(f"unknown queue action {action!r}")

    _write_snapshot(store, project)
    return _item_view(store, store.one("SELECT * FROM project_queue WHERE id=?", (int(item_id),)))


def delete_item(store, project, item_id, *, actor="owner"):
    """Owner/maintainer hard-delete of a queue item and its events."""
    init(store)
    with collar._COLLAR_LOCK:
        collar.check_egress(store, actor, "queue", byte_len=0)
        with store.tx():
            _require_item(store, project, item_id)
            store.x("DELETE FROM project_queue_events WHERE item_id=?", (int(item_id),))
            store.x("DELETE FROM project_queue WHERE id=? AND project=?", (int(item_id), project))
    _write_snapshot(store, project)
    return {"deleted": int(item_id), "project": project}


def _job_pool(j):
    host = (j.get("host") or j.get("host_pref") or "").strip()
    is_gpu = bool(j.get("gpu_mib"))
    return f"{host}_{'gpu' if is_gpu else 'cpu'}" if host else ("fleet_gpu" if is_gpu else "fleet_cpu")


def _sync_sb_jobs(store):
    """Deterministically mirror active Switchboard `sb run` jobs that have no manual queue item yet."""
    touched = set()
    rows = store.q("SELECT * FROM jobs WHERE state IN ('queued','running','stopping') ORDER BY created_at DESC LIMIT 200")
    for j in rows:
        proj = (j.get("project") or "").strip()
        if not proj:
            continue
        jid = j["id"]
        # Skip if already linked to any queue item (manual or mirrored)
        linked = store.one("SELECT id, state, job_id FROM project_queue WHERE job_id=?", (jid,))
        if linked:
            continue
        key = f"sbjob:{jid}"
        pool = _job_pool(j)
        st = "running" if j["state"] in ("running", "stopping") else "queued"
        res = {}
        if j.get("threads"):
            res["threads"] = j["threads"]
        if j.get("mem_mib"):
            res["mem_gib"] = round(j["mem_mib"] / 1024, 2)
        if j.get("gpu_mib"):
            res["gpu_gib"] = round(j["gpu_mib"] / 1024, 2)
        if j.get("hours"):
            res["hours"] = j["hours"]
        if j.get("host") or j.get("host_pref"):
            res["host"] = j.get("host") or j.get("host_pref")
        if j.get("lane"):
            res["lane"] = j["lane"]
        try:
            argv = json.loads(j.get("argv") or "[]")
            cmd = " ".join(str(x) for x in argv)[:2000] if isinstance(argv, list) else str(argv)[:2000]
        except ValueError:
            cmd = ""
        ts = now()
        existing = store.one("SELECT id FROM project_queue WHERE project=? AND key=?", (proj, key))
        if existing:
            store.x(
                "UPDATE project_queue SET state=?, pool=?, job_id=?, claimed_by=?, updated_at=? WHERE id=?",
                (st, pool, jid, j.get("host") or "switchboard", ts, existing["id"]),
            )
        else:
            with store.lock:
                cur = store.db.execute(
                    """INSERT INTO project_queue(project,key,title,pool,kind,priority,state,work_item,
                       command,cwd,payload_json,resources_json,soak,runs_done,requested_by,claimed_by,
                       claimed_at,job_id,attempts,max_attempts,notes,created_at,updated_at,started_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,0,?,?,?,?,1,1,?,?,?,?)""",
                    (proj, key, j.get("name") or jid, pool, "sb_job", 40, st, "",
                     cmd, j.get("cwd") or "", json.dumps({"source": "sb_jobs", "placer": j.get("placer") or ""}),
                     json.dumps(res), j.get("agent") or "", j.get("host") or "switchboard",
                     j.get("started_at") or ts, jid, j.get("reason") or "",
                     j.get("created_at") or ts, ts, j.get("started_at")),
                )
                iid = cur.lastrowid
                store.db.commit()
            _log_event(store, proj, iid, "hub", "synced_sb_job", f"{jid} ({st} on {pool})")
        touched.add(proj)
    return touched


def _sync_g4_queue(store, db_path=None, project="chemistry"):
    """Read-only deterministic mirror of chemistry's g4_continuous_queue.sqlite into chemistry's canonical queue."""
    if db_path is None:
        db_path = G4_QUEUE_DB
    if not db_path or not os.path.isfile(db_path):
        return False
    changed = False
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return False
    try:
        active = conn.execute(
            "SELECT * FROM tasks WHERE state IN ('queued','running','paused') ORDER BY priority ASC, id ASC"
        ).fetchall()
        recent = conn.execute(
            "SELECT * FROM tasks WHERE state IN ('completed','failed','cancelled') ORDER BY id DESC LIMIT 25"
        ).fetchall()
    except sqlite3.Error:
        return False
    finally:
        conn.close()

    state_map = {"completed": "done", "queued": "queued", "running": "running",
                 "paused": "paused", "failed": "failed", "cancelled": "cancelled"}
    ts = now()
    for r in list(active) + list(recent):
        r = dict(r)
        tkey = (r.get("task_key") or f"task-{r['id']}").strip()
        key = f"g4:{tkey}"
        pool = (r.get("target_pool") or "colab_g4").strip()
        if not POOL_RE.match(pool):
            pool = "colab_g4"
        st = state_map.get(r.get("state"), "queued")
        pri = max(1, min(int(r.get("priority") or 50), 100))
        wi = str(r.get("work_item") or "").strip()[:40]
        kind = (r.get("kind") or "colab_command").strip()
        if not KIND_RE.match(kind):
            kind = "colab_command"
        claimed = (r.get("claimed_by_slot") or "").strip() or None
        err = str(r.get("last_error") or "").strip()[:1000]
        rpath = str(r.get("result_path") or "").strip()[:500]
        try:
            payload = json.loads(r.get("payload_json") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        cmd = str(payload.get("command") or payload.get("cmd") or payload.get("script") or "")[:2000]
        payload_out = {**payload, "source": "g4_continuous_queue", "g4_task_id": r["id"],
                       "slot_affinity": r.get("slot_affinity") or "any"}
        if r.get("model_cache_key"):
            payload_out["model_cache_key"] = r["model_cache_key"]
        res = {}
        if r.get("threads"):
            res["threads"] = r["threads"]
        if r.get("ram_gib"):
            res["mem_gib"] = r["ram_gib"]
        if r.get("vram_gib"):
            res["gpu_gib"] = r["vram_gib"]
        if r.get("hours"):
            res["hours"] = r["hours"]
        existing = store.one("SELECT * FROM project_queue WHERE project=? AND key=?", (project, key))
        if existing:
            if (existing["state"] != st or existing["claimed_by"] != claimed or int(existing["priority"]) != pri
                    or (existing["last_error"] or "") != err or (existing["result_path"] or "") != rpath
                    or existing["pool"] != pool):
                store.x(
                    """UPDATE project_queue SET state=?, pool=?, priority=?, claimed_by=?, last_error=?,
                       result_path=?, attempts=?, started_at=COALESCE(started_at,?),
                       finished_at=?, updated_at=? WHERE id=?""",
                    (st, pool, pri, claimed, err, rpath, int(r.get("attempts") or 0),
                     r.get("started_utc"), r.get("completed_utc") if st in TERMINAL_STATES else None,
                     r.get("updated_utc") or ts, existing["id"]),
                )
                _log_event(store, project, existing["id"], "g4-sync", f"state->{st}",
                           (f"slot={claimed} " if claimed else "") + err[:200])
                changed = True
        else:
            with store.lock:
                cur = store.db.execute(
                    """INSERT INTO project_queue(project,key,title,pool,kind,priority,state,work_item,
                       command,cwd,payload_json,resources_json,soak,runs_done,requested_by,claimed_by,
                       claimed_at,attempts,max_attempts,result_path,last_error,notes,created_at,updated_at,
                       started_at,finished_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (project, key, tkey, pool, kind, pri, st, wi, cmd, "",
                     json.dumps(payload_out, ensure_ascii=False), json.dumps(res, ensure_ascii=False),
                     "g4-queue", claimed, r.get("started_utc"), int(r.get("attempts") or 0),
                     int(r.get("max_attempts") or 1), rpath, err,
                     f"synced from g4_continuous_queue.sqlite #{r['id']}",
                     r.get("created_utc") or ts, r.get("updated_utc") or ts,
                     r.get("started_utc"), r.get("completed_utc") if st in TERMINAL_STATES else None),
                )
                iid = cur.lastrowid
                store.db.commit()
            _log_event(store, project, iid, "g4-sync", "imported", f"g4 #{r['id']} {st} p{pri}")
            changed = True
    return changed


def tick(hub):
    """Deterministic hub reconciliation called from fleet_tick():
    1. Reconcile linked Switchboard jobs (job_id) -> running/done/failed + archived log/summary.
    2. Mirror active `sb run` jobs and chemistry's g4_continuous_queue.sqlite into canonical queues.
    3. Release expired `claimed` leases (where no live job is running) back to `queued` so token-exhausted
       fleet managers never wedge the queue."""
    init(hub.s)
    touched = set()
    now_ep = time.time()

    # 1. Reconcile linked Switchboard jobs
    linked = hub.s.q(
        "SELECT * FROM project_queue WHERE state IN ('queued','claimed','running') AND job_id IS NOT NULL AND job_id <> ''"
    )
    for row in linked:
        j = hub.s.one("SELECT * FROM jobs WHERE id=?", (row["job_id"],))
        if not j:
            continue
        jst = j["state"]
        if jst == "running" and row["state"] in ("queued", "claimed"):
            transition(hub.s, row["project"], row["id"], "start",
                       {"job_id": j["id"], "claimed_by": j.get("host") or row["claimed_by"] or "switchboard",
                        "note": f"synced from sb job ({jst})"}, actor="hub")
            touched.add(row["project"])
        elif jst in ("finished", "done"):
            if j.get("exit_code") != 0:
                reason = j.get("reason") or f"sb job {j['id']} {jst} with exit_code={j.get('exit_code')}"
                transition(hub.s, row["project"], row["id"], "fail",
                           {"error": reason, "requeue": False}, actor="hub")
            else:
                try:
                    arch = hub.s.one("SELECT log_path, summary FROM job_results WHERE job_id=?", (j["id"],))
                except Exception:
                    arch = None
                rpath = (arch["log_path"] if arch else "") or row["result_path"] or ""
                rsumm = (arch["summary"] if arch else "") or f"sb job {j['id']} exit 0"
                transition(hub.s, row["project"], row["id"], "done",
                           {"job_id": j["id"], "result_path": rpath, "summary": rsumm}, actor="hub")
            touched.add(row["project"])
        elif jst in ("failed", "stopped", "lost", "refused", "preempted"):
            reason = j.get("reason") or f"sb job {j['id']} {jst} (exit={j.get('exit_code')})"
            preempted = jst == "preempted" or "preempt" in reason.lower()
            transition(hub.s, row["project"], row["id"], "fail",
                       {"error": reason, "requeue": preempted}, actor="hub")
            touched.add(row["project"])

    # 2. Mirror active Switchboard jobs + chemistry's G4 queue into canonical queues
    touched |= _sync_sb_jobs(hub.s)
    if _sync_g4_queue(hub.s):
        touched.add("chemistry")

    # 3. Release expired claims that have no linked running job
    claimed = hub.s.q(
        "SELECT * FROM project_queue WHERE state='claimed' AND lease_until IS NOT NULL AND lease_until <> ''"
    )
    for row in claimed:
        if epoch(row["lease_until"]) <= now_ep:
            if row["job_id"]:
                j = hub.s.one("SELECT state FROM jobs WHERE id=?", (row["job_id"],))
                if j and j["state"] in ("queued", "running", "stopping"):
                    continue
            transition(hub.s, row["project"], row["id"], "release",
                       {"note": f"claim lease expired ({row['claimed_by']})"}, actor="hub")
            touched.add(row["project"])

    for proj in touched:
        _write_snapshot(hub.s, proj)
    try:
        lull_tick(hub)
    except Exception:
        pass
    return {"reconciled_projects": sorted(touched)}


# ---------- Idle-GPU Lull Keeper / Auto-Nudge (owner, 2026-12-06) ----------
LULL_SETTING_KEY = "lull_keeper"
LULL_LAST_KEY = "lull_keeper_last"
LULL_DEFAULTS = {
    "enabled": True,
    "lull_minutes": 10.0,
    "cooldown_minutes": 30.0,
    "opt_out": [],
    "targets": {},
}
LULL_NON_GPU_KINDS = frozenset({"cpu", "doc", "docs", "review", "note"})
LULL_MANAGER_RE = re.compile(r"(fleet|keeper|manag)", re.I)


def lull_config(store):
    """Return persisted Idle-GPU Lull Keeper settings merged with defaults."""
    saved = store.setting(LULL_SETTING_KEY) or {}
    cfg = dict(LULL_DEFAULTS)
    if isinstance(saved, dict):
        if "enabled" in saved:
            cfg["enabled"] = bool(saved["enabled"])
        if saved.get("lull_minutes") is not None:
            cfg["lull_minutes"] = max(1.0, min(float(saved["lull_minutes"]), 24 * 60.0))
        if saved.get("cooldown_minutes") is not None:
            cfg["cooldown_minutes"] = max(1.0, min(float(saved["cooldown_minutes"]), 24 * 60.0))
        if isinstance(saved.get("opt_out"), list):
            cfg["opt_out"] = sorted({str(p).strip() for p in saved["opt_out"] if str(p).strip()})
        if isinstance(saved.get("targets"), dict):
            cfg["targets"] = {str(k).strip(): str(v).strip() for k, v in saved["targets"].items()
                              if str(k).strip() and str(v).strip()}
    return cfg


def set_lull_config(store, b, project_scope=None):
    """Update Lull Keeper settings. Non-maintainer callers pass project_scope to restrict edits to their own project."""
    cfg = lull_config(store)
    if project_scope:
        for global_key in ("enabled", "lull_minutes", "cooldown_minutes"):
            if b.get(global_key) is not None:
                raise PermissionError(f"only the owner or switchboard maintainers may change {global_key}")
    if b.get("enabled") is not None:
        cfg["enabled"] = bool(b["enabled"])
    if b.get("lull_minutes") is not None:
        v = float(b["lull_minutes"])
        if not (1.0 <= v <= 24 * 60.0):
            raise ValueError("lull_minutes must be between 1 and 1440")
        cfg["lull_minutes"] = v
    if b.get("cooldown_minutes") is not None:
        v = float(b["cooldown_minutes"])
        if not (1.0 <= v <= 24 * 60.0):
            raise ValueError("cooldown_minutes must be between 1 and 1440")
        cfg["cooldown_minutes"] = v
    opt_out = set(cfg["opt_out"])
    if b.get("opt_out_project"):
        pid = str(b["opt_out_project"]).strip()
        if project_scope and pid != project_scope:
            raise PermissionError("agents may only opt out their own project")
        opt_out.add(pid)
    if b.get("opt_in_project"):
        pid = str(b["opt_in_project"]).strip()
        if project_scope and pid != project_scope:
            raise PermissionError("agents may only opt in their own project")
        opt_out.discard(pid)
    cfg["opt_out"] = sorted(opt_out)
    targets = dict(cfg["targets"])
    if b.get("target_project") is not None:
        pid = str(b["target_project"]).strip()
        if project_scope and pid != project_scope:
            raise PermissionError("agents may only set target for their own project")
        ag = str(b.get("target_agent") or "").strip()
        if not ag or ag.lower() in ("auto", "clear", "none"):
            targets.pop(pid, None)
        else:
            targets[pid] = ag
    cfg["targets"] = targets
    store.set_setting(LULL_SETTING_KEY, cfg)
    return lull_config(store)


def _gpu_pool_id(host_name, gpu_name):
    """Map (host, GPU model name) to its canonical sb queue pool name (e.g. host_v100, host_pro6000, host_4090)."""
    low = (gpu_name or "").lower()
    if "v100" in low:
        return f"{host_name}_v100"
    if "6000" in low or "blackwell" in low:
        return f"{host_name}_pro6000"
    if "5090" in low:
        return f"{host_name}_5090"
    if "4090" in low:
        return f"{host_name}_4090"
    if "3090" in low:
        return f"{host_name}_3090"
    if "a100" in low:
        return f"{host_name}_a100"
    if "h100" in low:
        return f"{host_name}_h100"
    if "l40" in low:
        return f"{host_name}_l40"
    return f"{host_name}_gpu"


def idle_gpu_pools(hub, cfg=None, rows=None):
    """Return {pool_id: info} for reachable, unhalted, non-pressed GPU pools with 0 running jobs and >=1 idle GPU."""
    from . import hosts
    cfg = cfg or hosts.load_config()
    halted = hosts.halted_hosts(hub, cfg)
    if rows is None:
        rows = {r["name"]: {"ok": r["ok"], "doc": json.loads(r["doc"]) if r["doc"] else {}}
                for r in hub.s.q("SELECT name, doc, ok FROM hosts")}
    running = hub.s.q("SELECT host, gpu_uuid, gpu_mib FROM jobs WHERE state IN ('running','stopping') AND gpu_mib IS NOT NULL AND gpu_mib > 0")
    pressure = getattr(hub, "_host_pressure", None) or {}
    skip_disp = (cfg.get("jobs") or {}).get("display_gpu") == "never"
    grouped = {}
    for h in cfg.get("hosts") or []:
        name = h["name"]
        if name in halted:
            continue
        if (pressure.get(name) or {}).get("tripped"):
            continue
        row = rows.get(name)
        if not row or not row.get("ok") or not row.get("doc"):
            continue
        cap = hosts.capacity(h, row["doc"])
        gpus = cap.get("gpus") or []
        if not gpus:
            continue
        host_running = [j for j in running if j.get("host") == name]
        running_uuids = {j["gpu_uuid"] for j in host_running if j.get("gpu_uuid")}
        running_unpinned = any(not j.get("gpu_uuid") for j in host_running)
        for g in gpus:
            if skip_disp and g.get("display"):
                continue
            pool_id = _gpu_pool_id(name, g.get("name"))
            entry = grouped.setdefault(pool_id, {
                "pool": pool_id, "host": name, "total_gpus": 0, "idle_gpus": [],
                "running_jobs": 0, "free_ram_gib": cap.get("free_ram_gib"),
            })
            entry["total_gpus"] += 1
            if running_unpinned or (g.get("uuid") and g["uuid"] in running_uuids):
                entry["running_jobs"] += 1
                continue
            util = g.get("util") or 0
            tot = g.get("vram_total_mib") or 0
            free = g.get("vram_free_mib") or 0
            if util <= 5 and tot > 0 and free >= 0.85 * tot:
                entry["idle_gpus"].append({
                    "uuid": g.get("uuid"), "name": (g.get("name") or "GPU").replace("NVIDIA ", ""),
                    "free_mib": free, "total_mib": tot,
                })
    return {pid: info for pid, info in grouped.items() if info["running_jobs"] == 0 and info["idle_gpus"]}


def _lull_target(hub, project, lcfg):
    """Choose ONE live, unpaused, non-exhausted agent on `project` (explicit target -> fleet manager -> lead)."""
    def usable(aid):
        if not aid:
            return None
        ag = hub.s.agent(aid)
        if not ag or ag.get("gone") or ag.get("paused") or ag.get("project") != project or ag.get("provider") == "shell":
            return None
        if hasattr(hub, "agent_exhausted") and hub.agent_exhausted(ag):
            return None
        return ag["id"]

    explicit = usable((lcfg.get("targets") or {}).get(project))
    if explicit:
        return explicit
    agents = [a for a in hub.s.agents() if a.get("project") == project and not a.get("gone")]
    for a in sorted(agents, key=lambda x: x["id"]):
        if LULL_MANAGER_RE.search(f"{a['id']} {a.get('title') or ''} {a.get('role') or ''}"):
            hit = usable(a["id"])
            if hit:
                return hit
    lead = hub.lead_of(project) if hasattr(hub, "lead_of") else None
    return usable(lead)


def _matching_runnable(store, project, pool_id, host_name, limit=3):
    """Top unblocked, unpaused queued items for `project` matching `pool_id`, `<host>_gpu`, or GPU-compatible `any`."""
    host_gpu = f"{host_name}_gpu"
    rows = store.q(
        """SELECT * FROM project_queue
           WHERE project=? AND state='queued' AND pool IN (?, ?, 'any')
           ORDER BY CASE WHEN pool=? THEN 0 WHEN pool=? THEN 1 ELSE 2 END,
                    priority ASC, soak ASC, id ASC""",
        (project, pool_id, host_gpu, pool_id, host_gpu),
    )
    out = []
    for r in rows:
        if r["pool"] == "any" and (r.get("kind") or "").lower() in LULL_NON_GPU_KINDS:
            continue
        blocked, _ = _dep_status(store, r["depends_on"])
        if blocked:
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def lull_tick(hub, cfg=None, rows=None, now_s=None):
    """Quietly nudge a project's fleet manager/lead when >=1 GPU pool sits idle past lull_minutes with runnable
    queued items. Rate-limited per (project, pool), respects HALT/pause/dependencies/opt-out, never spams owner."""
    init(hub.s)
    now_s = time.time() if now_s is None else now_s
    lcfg = lull_config(hub.s)
    idle_since = hub.__dict__.setdefault("_lull_idle_since", {})
    if not lcfg["enabled"]:
        idle_since.clear()
        return []
    pools = idle_gpu_pools(hub, cfg=cfg, rows=rows)
    for gone in [p for p in idle_since if p not in pools]:
        idle_since.pop(gone, None)
    for pid in pools:
        idle_since.setdefault(pid, now_s)
    lull_s = lcfg["lull_minutes"] * 60.0
    cool_s = lcfg["cooldown_minutes"] * 60.0
    opt_out = set(lcfg["opt_out"])
    last_nudged = dict(hub.s.setting(LULL_LAST_KEY) or {})
    from . import inbox
    queued_projects = [r["project"] for r in hub.s.q(
        "SELECT DISTINCT project FROM project_queue WHERE state='queued' ORDER BY project"
    )]
    nudges = []
    dirty_last = False
    for pool_id, info in sorted(pools.items()):
        idle_for = now_s - idle_since[pool_id]
        if idle_for < lull_s:
            continue
        for proj in queued_projects:
            if proj in opt_out:
                continue
            prow = hub.s.project(proj)
            if not prow or prow.get("paused") or prow.get("archived"):
                continue
            if inbox.dispatch_paused(hub.s, project=proj, now_s=now_s):
                continue
            ckey = f"{proj}:{pool_id}"
            if now_s - float(last_nudged.get(ckey) or 0.0) < cool_s:
                continue
            items = _matching_runnable(hub.s, proj, pool_id, info["host"], limit=3)
            if not items:
                continue
            target = _lull_target(hub, proj, lcfg)
            if not target or inbox.dispatch_paused(hub.s, agent=target, now_s=now_s):
                continue
            if hub.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state='queued' AND body LIKE '[LULL KEEPER]%'",
                         (target,)):
                continue
            model = info["idle_gpus"][0]["name"]
            ram_s = f", {info['free_ram_gib']}G RAM free" if info.get("free_ram_gib") is not None else ""
            lines = [
                f"[LULL KEEPER] Pool `{pool_id}` on {info['host']} has {len(info['idle_gpus'])}/{info['total_gpus']} "
                f"idle GPU(s) ({model}{ram_s}) with 0 running jobs for {int(idle_for // 60)}m.",
                f"Top runnable items in `sb queue --project {proj}`:",
            ]
            for it in items:
                lines.append(f"  - #{it['id']} [p{it['priority']} {it['pool']}] {it['title'][:90]}")
            lines.append(f"Claim & launch when ready: `sb queue claim --pool {pool_id}` (opt out: `sb queue lull --opt-out`).")
            bucket = int(now_s // max(60, int(cool_s)))
            try:
                hub.s.enqueue(target, "\n".join(lines), frm="system", idem=f"lull:{proj}:{pool_id}:{bucket}")
                last_nudged[ckey] = now_s
                dirty_last = True
                nudges.append({"project": proj, "pool": pool_id, "target": target,
                               "idle_gpus": len(info["idle_gpus"]), "items": [it["id"] for it in items]})
            except Exception:
                pass
    if dirty_last:
        # Prune stale cooldown entries older than 7 days before persisting
        cutoff = now_s - 7 * 86400
        hub.s.set_setting(LULL_LAST_KEY, {k: v for k, v in last_nudged.items() if float(v or 0) >= cutoff})
    return nudges


def lull_status(hub, cfg=None, rows=None, now_s=None):
    """Return Lull Keeper config, currently idle GPU pools with lull age, and recent nudge timestamps."""
    init(hub.s)
    now_s = time.time() if now_s is None else now_s
    lcfg = lull_config(hub.s)
    pools = idle_gpu_pools(hub, cfg=cfg, rows=rows)
    idle_since = getattr(hub, "_lull_idle_since", None) or {}
    out_pools = []
    for pool_id, info in sorted(pools.items()):
        since = idle_since.get(pool_id)
        age_m = round((now_s - since) / 60.0, 1) if since else 0.0
        out_pools.append({
            "pool": pool_id, "host": info["host"], "idle_gpus": len(info["idle_gpus"]),
            "total_gpus": info["total_gpus"], "model": info["idle_gpus"][0]["name"],
            "free_ram_gib": info.get("free_ram_gib"), "idle_minutes": age_m,
            "lull_ready": bool(since and (now_s - since) >= lcfg["lull_minutes"] * 60.0),
        })
    return {
        "config": lcfg,
        "idle_pools": out_pools,
        "last_nudged": hub.s.setting(LULL_LAST_KEY) or {},
    }
