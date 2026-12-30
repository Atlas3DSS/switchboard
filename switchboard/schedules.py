"""Durable Switchboard recurring schedules & reminders (`sb schedule`).

Canonical hub-owned replacement for internal agent crons (owner directive 2026-12-20:
"you also launched chron jobs within yourself -- not within SB -- this is a core rules violation
you must always use SB for these things").

Stored in SQLite (`schedules` + `schedule_runs`), survives agent `/clear`, restarts, and reboots,
deduplicates firing per `(schedule_id, slot)` so hub restarts never double-fire, and skips missed
downtime slots instead of bursting overdue reminders.

Supported schedule specs (tz='local' default or 'utc'):
  - `daily:HH:MM`                  every day at HH:MM
  - `monthly:DD@HH:MM`             monthly on day DD (1..31, clamped to month length) at HH:MM
  - `weekly:mon,wed,fri@HH:MM`     weekly on named weekdays (mon..sun) at HH:MM
  - `every:Nm` / `every:Nh` / `every:Nd`   fixed interval (>=5m for agents, >=1m for owner)
  - `cron:MIN HOUR DOM MON DOW`    standard 5-field cron (pure stdlib parser)
  - `once:YYYY-MM-DDTHH:MM`        one-shot wall-clock time (auto-disables after firing)

Actions (`kind`):
  - `notify`: fires `hub.notify(...)` (dashboard + phone gate)
  - `send`:   delivers a Switchboard message to `target` (project-scoped for non-owner agents)
  - `work`:   adds an item to the project's Switchboard work queue
"""
import calendar
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import time

from . import barrier, hosts
from .store import epoch, iso_from_epoch, now

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
KINDS = frozenset({"notify", "send", "work"})
WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
MIN_AGENT_INTERVAL_S = 300  # 5 minutes minimum for agent-created schedules
MIN_OWNER_INTERVAL_S = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  agent TEXT,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  target TEXT,
  message TEXT NOT NULL,
  spec TEXT NOT NULL,
  tz TEXT NOT NULL DEFAULT 'local',
  enabled INTEGER NOT NULL DEFAULT 1,
  respect_halt INTEGER NOT NULL DEFAULT 1,
  next_run_at TEXT,
  last_run_at TEXT,
  last_slot TEXT,
  last_status TEXT,
  last_error TEXT,
  runs_count INTEGER NOT NULL DEFAULT 0,
  max_runs INTEGER,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, name)
);
CREATE INDEX IF NOT EXISTS schedules_next ON schedules(enabled, next_run_at);
CREATE TABLE IF NOT EXISTS schedule_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  schedule_id TEXT NOT NULL,
  slot TEXT NOT NULL,
  fired_at TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT,
  UNIQUE(schedule_id, slot)
);
CREATE INDEX IF NOT EXISTS schedule_runs_sched ON schedule_runs(schedule_id, id DESC);
"""


def _store(hub_or_store):
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def init(hub_or_store):
    s = _store(hub_or_store)
    with s.lock:
        s.db.executescript(SCHEMA)


# ---------- pure-stdlib schedule parser & next-fire calculator ----------
def _local_tz():
    return datetime.now().astimezone().tzinfo


def _tzinfo(tz_name):
    t = str(tz_name or "local").strip().lower()
    if t in ("local", ""):
        return _local_tz(), "local"
    if t == "utc":
        return timezone.utc, "utc"
    raise ValueError(f"unsupported tz {tz_name!r}; expected 'local' or 'utc'")


def _parse_hhmm(raw):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(raw or "").strip())
    if not m:
        raise ValueError(f"invalid HH:MM time {raw!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"time out of range: {raw!r}")
    return hh, mm


def _parse_cron_field(expr, lo, hi, *, sunday_7=False):
    vals = set()
    for part in str(expr or "").strip().split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty cron segment in {expr!r}")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise ValueError(f"invalid cron step in {expr!r}")
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"invalid cron range in {expr!r}")
            start, end = int(a), int(b)
        elif base.isdigit():
            start = end = int(base)
        else:
            raise ValueError(f"invalid cron token {part!r}")
        if sunday_7:
            if start == 7:
                start = 0
            if end == 7:
                end = 7  # keep range 0..7 intact before mapping 7->0
        if start < lo or end > (7 if sunday_7 else hi) or start > end:
            raise ValueError(f"cron value out of range [{lo}..{hi}] in {expr!r}")
        for v in range(start, end + 1, step):
            vals.add(0 if (sunday_7 and v == 7) else v)
    if not vals:
        raise ValueError(f"empty cron field {expr!r}")
    return sorted(vals)


def parse_spec(spec, *, is_owner=False):
    """Validate and normalize a schedule spec string -> `(canonical_spec, parsed_dict)`."""
    raw = str(spec or "").strip()
    if ":" not in raw:
        raise ValueError(
            f"invalid schedule spec {raw!r}; expected daily:HH:MM, monthly:DD@HH:MM, "
            "weekly:mon,wed@HH:MM, every:Nm|Nh|Nd, cron:M H D M W, or once:YYYY-MM-DDTHH:MM"
        )
    kind, rest = raw.split(":", 1)
    kind = kind.strip().lower()
    rest = rest.strip()

    if kind == "daily":
        hh, mm = _parse_hhmm(rest)
        return f"daily:{hh:02d}:{mm:02d}", {"type": "daily", "hour": hh, "minute": mm}

    if kind == "monthly":
        if "@" not in rest:
            raise ValueError(f"monthly spec must be monthly:DD@HH:MM (got {raw!r})")
        day_s, tm_s = rest.split("@", 1)
        if not day_s.strip().isdigit():
            raise ValueError(f"monthly day must be 1..31 (got {day_s!r})")
        day = int(day_s.strip())
        if not (1 <= day <= 31):
            raise ValueError(f"monthly day must be 1..31 (got {day})")
        hh, mm = _parse_hhmm(tm_s)
        return f"monthly:{day}@{hh:02d}:{mm:02d}", {"type": "monthly", "day": day, "hour": hh, "minute": mm}

    if kind == "weekly":
        if "@" not in rest:
            raise ValueError(f"weekly spec must be weekly:mon,wed@HH:MM (got {raw!r})")
        days_s, tm_s = rest.split("@", 1)
        dnums = []
        dnames = []
        for tok in days_s.split(","):
            k = tok.strip().lower()[:3]
            if k not in WEEKDAYS:
                raise ValueError(f"unknown weekday {tok!r}; expected mon..sun")
            if WEEKDAYS[k] not in dnums:
                dnums.append(WEEKDAYS[k])
                dnames.append(k)
        if not dnums:
            raise ValueError("weekly spec requires at least one weekday")
        hh, mm = _parse_hhmm(tm_s)
        order = sorted(zip(dnums, dnames))
        return (
            f"weekly:{','.join(n for _, n in order)}@{hh:02d}:{mm:02d}",
            {"type": "weekly", "days": [d for d, _ in order], "hour": hh, "minute": mm},
        )

    if kind == "every":
        m = re.fullmatch(r"(\d+)\s*([mhd])", rest.lower())
        if not m:
            raise ValueError(f"every spec must be every:Nm, every:Nh, or every:Nd (got {raw!r})")
        n, unit = int(m.group(1)), m.group(2)
        mult = {"m": 60, "h": 3600, "d": 86400}[unit]
        secs = n * mult
        min_s = MIN_OWNER_INTERVAL_S if is_owner else MIN_AGENT_INTERVAL_S
        if secs < min_s:
            raise ValueError(f"interval {rest!r} below minimum ({min_s // 60}m)")
        if secs > 366 * 86400:
            raise ValueError("interval exceeds 366 days")
        return f"every:{n}{unit}", {"type": "every", "seconds": secs}

    if kind == "cron":
        fields = rest.split()
        if len(fields) != 5:
            raise ValueError(f"cron spec needs 5 fields: MIN HOUR DOM MON DOW (got {rest!r})")
        mins = _parse_cron_field(fields[0], 0, 59)
        hours = _parse_cron_field(fields[1], 0, 23)
        doms = _parse_cron_field(fields[2], 1, 31)
        mons = _parse_cron_field(fields[3], 1, 12)
        dows = _parse_cron_field(fields[4], 0, 6, sunday_7=True)  # 0=Sun..6=Sat
        # Enforce anti-spam frequency guard for non-owner agents (at most once per 5 min).
        if not is_owner and len(mins) > 12:
            raise ValueError("agent cron schedule fires more often than every 5 minutes")
        return f"cron:{' '.join(fields)}", {
            "type": "cron",
            "minutes": set(mins),
            "hours": set(hours),
            "doms": set(doms),
            "mons": set(mons),
            "dows": set(dows),
            "dom_star": fields[2] == "*",
            "dow_star": fields[4] == "*",
        }

    if kind == "once":
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?", rest)
        if not m:
            raise ValueError(f"once spec must be once:YYYY-MM-DDTHH:MM (got {raw!r})")
        y, mo, d, hh, mm, ss = (int(x or 0) for x in m.groups())
        dt = datetime(y, mo, d, hh, mm, ss)
        return f"once:{dt.strftime('%Y-%m-%dT%H:%M')}", {"type": "once", "dt": dt}

    raise ValueError(f"unknown schedule type {kind!r}")


def next_run_after(spec, tz_name="local", after_ts=None, *, is_owner=True):
    """Compute the next UTC ISO timestamp strictly after `after_ts` (epoch seconds), or None if exhausted."""
    _, parsed = parse_spec(spec, is_owner=is_owner)
    tzi, _ = _tzinfo(tz_name)
    base_ts = time.time() if after_ts is None else float(after_ts)
    ptype = parsed["type"]

    if ptype == "every":
        return iso_from_epoch(base_ts + parsed["seconds"])

    if ptype == "once":
        target = parsed["dt"].replace(tzinfo=tzi)
        ts = target.timestamp()
        return iso_from_epoch(ts) if ts > base_ts else None

    cur_local = datetime.fromtimestamp(base_ts, tz=tzi)

    if ptype == "daily":
        cand = cur_local.replace(hour=parsed["hour"], minute=parsed["minute"], second=0, microsecond=0)
        if cand.timestamp() <= base_ts:
            cand = (cur_local + timedelta(days=1)).replace(
                hour=parsed["hour"], minute=parsed["minute"], second=0, microsecond=0
            )
        return iso_from_epoch(cand.timestamp())

    if ptype == "weekly":
        days = set(parsed["days"])
        for delta in range(0, 8):
            d = (cur_local + timedelta(days=delta)).replace(
                hour=parsed["hour"], minute=parsed["minute"], second=0, microsecond=0
            )
            if d.weekday() in days and d.timestamp() > base_ts:
                return iso_from_epoch(d.timestamp())
        return None

    if ptype == "monthly":
        y, mo = cur_local.year, cur_local.month
        for _ in range(0, 24):
            max_day = calendar.monthrange(y, mo)[1]
            d = min(parsed["day"], max_day)
            cand = datetime(y, mo, d, parsed["hour"], parsed["minute"], 0, tzinfo=tzi)
            if cand.timestamp() > base_ts:
                return iso_from_epoch(cand.timestamp())
            mo += 1
            if mo > 12:
                mo = 1
                y += 1
        return None

    if ptype == "cron":
        # Walk minute-by-minute with fast skips across non-matching months/days/hours (up to 4 years).
        cand = (cur_local.replace(second=0, microsecond=0) + timedelta(minutes=1))
        limit = cur_local + timedelta(days=366 * 4)
        while cand <= limit:
            if cand.month not in parsed["mons"]:
                mo = cand.month + 1
                y = cand.year + (1 if mo > 12 else 0)
                mo = 1 if mo > 12 else mo
                cand = datetime(y, mo, 1, 0, 0, 0, tzinfo=tzi)
                continue
            # Standard cron semantics: 0=Sun..6=Sat (Python weekday(): Mon=0..Sun=6 -> (wd+1)%7).
            cron_dow = (cand.weekday() + 1) % 7
            dom_ok = cand.day in parsed["doms"]
            dow_ok = cron_dow in parsed["dows"]
            if parsed["dom_star"] and parsed["dow_star"]:
                day_ok = True
            elif parsed["dom_star"]:
                day_ok = dow_ok
            elif parsed["dow_star"]:
                day_ok = dom_ok
            else:
                day_ok = dom_ok or dow_ok
            if not day_ok:
                cand = (cand + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                continue
            if cand.hour not in parsed["hours"]:
                cand = (cand + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
                continue
            if cand.minute not in parsed["minutes"]:
                cand = cand + timedelta(minutes=1)
                continue
            return iso_from_epoch(cand.timestamp())
        return None

    return None


# ---------- CRUD ----------
def _view(row, runs=None):
    if not row:
        return None
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    d["respect_halt"] = bool(d.get("respect_halt"))
    if runs is not None:
        d["runs"] = [dict(r) for r in runs]
    return d


def list_schedules(hub_or_store, *, project=None, include_disabled=True, limit=100):
    s = _store(hub_or_store)
    init(s)
    sql, args = "SELECT * FROM schedules WHERE 1=1", []
    if project:
        sql += " AND project=?"
        args.append(project)
    if not include_disabled:
        sql += " AND enabled=1"
    sql += " ORDER BY enabled DESC, next_run_at IS NULL, next_run_at ASC, name ASC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    return [_view(r) for r in s.q(sql, args)]


def get_schedule(hub_or_store, sid, *, with_runs=True):
    s = _store(hub_or_store)
    init(s)
    row = s.one("SELECT * FROM schedules WHERE id=?", (sid,))
    if not row:
        return None
    runs = s.q("SELECT * FROM schedule_runs WHERE schedule_id=? ORDER BY id DESC LIMIT 20", (sid,)) if with_runs else None
    return _view(row, runs=runs)


def _check_scope(store, actor, is_owner, project, target_kind, target):
    if is_owner:
        return
    ag = store.agent(actor) if actor else None
    if not ag or ag.get("gone"):
        raise PermissionError("schedules require an authenticated agent or owner")
    if barrier.unlimited(ag.get("project")):
        return
    if project != ag.get("project"):
        raise PermissionError(f"agent {actor} may only manage schedules in project {ag.get('project')!r}, not {project!r}")
    if target_kind == "send" and target:
        t_ag = store.agent(target)
        if t_ag and t_ag.get("project") != ag.get("project"):
            raise PermissionError(f"agent {actor} cannot schedule cross-project sends to {target!r}")
        if not t_ag and store.project(target) and target != ag.get("project"):
            raise PermissionError(f"agent {actor} cannot schedule cross-project sends to project {target!r}")


def create_schedule(hub_or_store, payload, *, actor="owner", is_owner=False, now_ts=None):
    """Create (or reject duplicate name in project) a durable Switchboard schedule."""
    if not isinstance(payload, dict):
        raise ValueError("schedule payload must be a JSON object")
    s = _store(hub_or_store)
    init(s)

    name = str(payload.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("name: letters, digits, . _ - up to 64 chars starting with letter or digit")

    actor_ag = s.agent(actor) if (actor and actor not in ("owner", "system")) else None
    project = str(payload.get("project") or (actor_ag["project"] if actor_ag else "switchboard")).strip()
    if not project:
        raise ValueError("project is required")

    kind = str(payload.get("kind") or "notify").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(sorted(KINDS))}")

    message = " ".join(str(payload.get("message") or "").split())[:2000]
    if not message:
        raise ValueError("message is required")

    target = str(payload.get("target") or payload.get("to") or "").strip() or None
    if kind == "send" and not target:
        target = actor if actor_ag else None
    if kind == "send" and not target:
        raise ValueError("kind='send' requires --to TARGET")

    _check_scope(s, actor, is_owner, project, kind, target)

    canon_spec, _ = parse_spec(payload.get("spec"), is_owner=is_owner)
    _, tz_norm = _tzinfo(payload.get("tz") or "local")
    respect_halt = 1 if payload.get("respect_halt", True) else 0
    max_runs = int(payload["max_runs"]) if payload.get("max_runs") not in (None, "") else None
    if max_runs is not None and max_runs < 1:
        raise ValueError("max_runs must be >= 1")

    base_ts = time.time() if now_ts is None else float(now_ts)
    nxt = next_run_after(canon_spec, tz_norm, after_ts=base_ts, is_owner=True)
    if nxt is None:
        raise ValueError(f"schedule spec {canon_spec!r} has no future run time")

    sid = "sch-" + os.urandom(4).hex()
    ts_iso = now()
    try:
        s.x(
            """INSERT INTO schedules(
                 id, project, agent, name, kind, target, message, spec, tz, enabled, respect_halt,
                 next_run_at, runs_count, max_runs, created_by, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,1,?,?,0,?,?,?,?)""",
            (
                sid, project, actor if actor_ag else None, name, kind, target, message,
                canon_spec, tz_norm, respect_halt, nxt, max_runs, actor or "owner", ts_iso, ts_iso,
            ),
        )
    except sqlite3.IntegrityError:
        raise ValueError(f"schedule named {name!r} already exists in project {project!r}")
    s.event(actor or "owner", "schedule_add", f"{sid} ({project}/{name}) {canon_spec} -> {kind}:{target or '-'} next={nxt}")
    return get_schedule(s, sid)


def set_enabled(hub_or_store, sid, enabled, *, actor="owner", is_owner=False, now_ts=None):
    s = _store(hub_or_store)
    init(s)
    row = s.one("SELECT * FROM schedules WHERE id=?", (sid,))
    if not row:
        raise LookupError(f"unknown schedule {sid}")
    _check_scope(s, actor, is_owner, row["project"], row["kind"], row["target"])
    en = 1 if enabled else 0
    nxt = row["next_run_at"]
    if en:
        base_ts = time.time() if now_ts is None else float(now_ts)
        nxt = next_run_after(row["spec"], row["tz"], after_ts=base_ts, is_owner=True)
    s.x("UPDATE schedules SET enabled=?, next_run_at=?, updated_at=? WHERE id=?", (en, nxt, now(), sid))
    return get_schedule(s, sid)


def delete_schedule(hub_or_store, sid, *, actor="owner", is_owner=False):
    s = _store(hub_or_store)
    init(s)
    row = s.one("SELECT * FROM schedules WHERE id=?", (sid,))
    if not row:
        raise LookupError(f"unknown schedule {sid}")
    _check_scope(s, actor, is_owner, row["project"], row["kind"], row["target"])
    with s.tx():
        s.db.execute("DELETE FROM schedule_runs WHERE schedule_id=?", (sid,))
        s.db.execute("DELETE FROM schedules WHERE id=?", (sid,))
    s.event(actor or "owner", "schedule_rm", f"{sid} ({row['project']}/{row['name']})")
    return {"ok": True, "deleted": sid}


# ---------- execution & hub tick ----------
def _execute_one(hub, row, slot, *, manual=False, now_ts=None):
    s = hub.s
    sid = row["id"]
    ts_now = time.time() if now_ts is None else float(now_ts)
    fired_at = iso_from_epoch(ts_now)

    # Atomically claim (schedule_id, slot) so restarts/concurrent ticks can NEVER double-fire a slot.
    with s.tx():
        cur = s.db.execute(
            "INSERT OR IGNORE INTO schedule_runs(schedule_id, slot, fired_at, status, detail) VALUES(?,?,?,'running','')",
            (sid, slot, fired_at),
        )
        if cur.rowcount == 0:
            return {"schedule_id": sid, "slot": slot, "status": "duplicate_skipped"}

    status = "ok"
    detail = ""
    try:
        if not manual and row.get("respect_halt") and row["kind"] == "send" and hosts.halt_state(hub):
            status = "skipped_halt"
            detail = "HALT active; skipped scheduled agent send"
        elif row["kind"] == "notify":
            hub.notify(
                row.get("agent") or "owner",
                f"[schedule:{row['name']}] {row['message']}",
                kind="schedule",
                level="info",
                idem=f"sched:{sid}:{slot}",
                project=row["project"],
            )
            detail = f"notified project={row['project']}"
        elif row["kind"] == "send":
            body_text = f"[Switchboard schedule '{row['name']}' ({row['spec']})]\n{row['message']}"
            res = hub.send({
                "to": row["target"],
                "from": "system",
                "body": body_text,
                "idem": f"sched:{sid}:{slot}",
            })
            detail = f"sent {(res.get('message') or {}).get('id') or 'ok'} -> {row['target']}"
        elif row["kind"] == "work":
            from . import fleet
            w = fleet.work_add(hub, {
                "project": row["project"],
                "title": f"[{row['name']}] {row['message'][:120]}",
                "detail": row["message"],
                "agent": row.get("target") or row.get("agent"),
                "from": "system",
            })
            detail = f"work #{w.get('id')}"
    except Exception as e:
        status = "error"
        detail = f"{type(e).__name__}: {e}"[:400]

    new_runs = int(row.get("runs_count") or 0) + (1 if status == "ok" else 0)
    max_runs = row.get("max_runs")
    is_once = str(row.get("spec") or "").startswith("once:")
    still_enabled = bool(row.get("enabled"))
    if manual:
        nxt = row.get("next_run_at")
    else:
        if is_once or (max_runs is not None and new_runs >= int(max_runs)):
            still_enabled = False
            nxt = None
        else:
            # Always advance strictly past max(now, slot) so missed downtime never causes a catch-up burst.
            slot_ts = epoch(slot) if re.match(r"^\d{4}-\d{2}-\d{2}T", str(slot)) else ts_now
            nxt = next_run_after(row["spec"], row["tz"], after_ts=max(ts_now, slot_ts), is_owner=True)
            if nxt is None:
                still_enabled = False

    with s.tx():
        s.db.execute(
            "UPDATE schedule_runs SET status=?, detail=? WHERE schedule_id=? AND slot=?",
            (status, detail, sid, slot),
        )
        s.db.execute(
            """UPDATE schedules SET enabled=?, next_run_at=?, last_run_at=?, last_slot=?,
                 last_status=?, last_error=?, runs_count=?, updated_at=? WHERE id=?""",
            (
                int(still_enabled), nxt, fired_at, slot, status,
                (detail if status == "error" else None), new_runs, fired_at, sid,
            ),
        )
    s.event(row.get("agent") or "system", "schedule_fire", f"{sid} ({row['name']}) [{status}] {detail}")
    return {"schedule_id": sid, "name": row["name"], "slot": slot, "status": status, "detail": detail, "next_run_at": nxt}


def run_now(hub, sid, *, actor="owner", is_owner=False, now_ts=None):
    """Trigger a schedule immediately on demand without disrupting its recurring cadence."""
    s = hub.s
    init(s)
    row = s.one("SELECT * FROM schedules WHERE id=?", (sid,))
    if not row:
        raise LookupError(f"unknown schedule {sid}")
    _check_scope(s, actor, is_owner, row["project"], row["kind"], row["target"])
    ts_now = time.time() if now_ts is None else float(now_ts)
    slot = f"manual-{iso_from_epoch(ts_now)}-{os.urandom(2).hex()}"
    return _execute_one(hub, dict(row), slot, manual=True, now_ts=ts_now)


def tick(hub, *, now_ts=None):
    """Run all due enabled schedules (called periodically from Hub.fleet_tick)."""
    s = hub.s
    init(s)
    ts_now = time.time() if now_ts is None else float(now_ts)
    now_iso = iso_from_epoch(ts_now)
    due = s.q(
        "SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=? "
        "ORDER BY next_run_at ASC LIMIT 50",
        (now_iso,),
    )
    fired = []
    for row in due:
        slot = row["next_run_at"]
        fired.append(_execute_one(hub, row, slot, manual=False, now_ts=ts_now))
    return fired
