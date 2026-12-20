"""Natural idle-agent auto-collapse & scale-to-zero wake-on-message (zero data loss).

Idle unpinned agents (and unpinned 'auto' leads when an entire project has zero active work,
zero running jobs/sweeps, and zero queued messages) collapse cleanly out of the live roster/PTY
while preserving 100% of on-disk transcripts, memory, notes, and `sb resume` state. Any agent
with a role toggled ON (lead, architect, illustrator, or explicitly pinned seat) is exempt from
idle auto-collapse and stays alive regardless of idle time. When a message, `sb send <project>`,
or explicit wake targets a collapsed project, Switchboard deterministically respawns/resumes the
orchestrator on the highest-headroom healthy account from `quota.py`.

Default `enabled=False` until explicitly turned ON by the owner (`sb collapse on`).
"""
import threading
import time

from . import discovery, handoff, memory, nodes, provider_ban, queues, quota, spawner
from .store import epoch, iso_from_epoch, now

SETTING_CFG = "idle_collapse"
SETTING_ARCHIVE = "collapsed_agents"
SETTING_STALE_CFG = "stale_queue_collapse"
DEFAULTS = {
    "enabled": False,          # stays OFF until owner verifies & enables
    "idle_minutes": 30.0,
    "lead_idle_minutes": 60.0,
    "pinned": [],              # explicit opt-out agent IDs (agents with any role toggled ON are always exempt)
}
STALE_DEFAULTS = {
    "enabled": True,           # permanent >7d stale work/queue auto-collapse into cold --all history
    "stale_days": 7.0,
}
STALE_TICK_EVERY_S = 900.0
_LAST_STALE_TICK = 0.0


def config(store):
    saved = store.setting(SETTING_CFG) or {}
    cfg = dict(DEFAULTS)
    if isinstance(saved, dict):
        if "enabled" in saved:
            cfg["enabled"] = bool(saved["enabled"])
        if saved.get("idle_minutes") is not None:
            cfg["idle_minutes"] = max(5.0, min(float(saved["idle_minutes"]), 24 * 60.0))
        if saved.get("lead_idle_minutes") is not None:
            cfg["lead_idle_minutes"] = max(5.0, min(float(saved["lead_idle_minutes"]), 24 * 60.0))
        if isinstance(saved.get("pinned"), list):
            cfg["pinned"] = sorted({str(x).strip() for x in saved["pinned"] if str(x).strip()})
    return cfg


def set_config(store, b):
    cfg = config(store)
    if b.get("enabled") is not None:
        cfg["enabled"] = bool(b["enabled"])
    if b.get("idle_minutes") is not None:
        v = float(b["idle_minutes"])
        if not (5.0 <= v <= 24 * 60.0):
            raise ValueError("idle_minutes must be between 5 and 1440")
        cfg["idle_minutes"] = v
    if b.get("lead_idle_minutes") is not None:
        v = float(b["lead_idle_minutes"])
        if not (5.0 <= v <= 24 * 60.0):
            raise ValueError("lead_idle_minutes must be between 5 and 1440")
        cfg["lead_idle_minutes"] = v
    pinned = set(cfg["pinned"])
    if b.get("pin"):
        pinned.add(str(b["pin"]).strip())
    if b.get("unpin"):
        pinned.discard(str(b["unpin"]).strip())
    cfg["pinned"] = sorted(pinned)
    store.set_setting(SETTING_CFG, cfg)
    return config(store)


_ARCHIVE_LOCK = threading.RLock()


def archived(store):
    raw = store.setting(SETTING_ARCHIVE) or {}
    return dict(raw) if isinstance(raw, dict) else {}


def _archive_put(store, aid, snap):
    with _ARCHIVE_LOCK:
        arc = archived(store)
        arc[aid] = snap
        store.set_setting(SETTING_ARCHIVE, arc)


def _archive_pop(store, aid):
    with _ARCHIVE_LOCK:
        arc = archived(store)
        removed = arc.pop(aid, None)
        if removed is not None:
            store.set_setting(SETTING_ARCHIVE, arc)
        return removed


def _agent_idle_seconds(hub, a, now_s):
    ts = max(
        epoch(a.get("last_activity")) or 0.0,
        epoch(a.get("last_reply_at")) or 0.0,
        epoch(a.get("created_at")) or 0.0,
    )
    t = hub.t.term(a["id"]) if hasattr(hub, "t") and hasattr(hub.t, "term") else None
    if t and getattr(t, "last_output", None):
        ts = max(ts, float(t.last_output))
    return max(0.0, now_s - ts) if ts else 0.0


def _project_has_active_work(hub, pid, live_agents):
    """True when project has any busy agent, queued message, open blocking decision, running job, or running sweep."""
    s = hub.s
    for a in live_agents:
        if a.get("project") != pid:
            continue
        st = hub.t.status(a)["state"] if hasattr(hub, "t") else (a.get("state") or "idle")
        if st == "busy":
            return True, f"agent {a['id']} busy"
        t = hub.t.term(a["id"]) if hasattr(hub, "t") and hasattr(hub.t, "term") else None
        if t and t.background():
            return True, f"agent {a['id']} has background shells"
    if s.one("SELECT 1 n FROM messages m JOIN agents a ON a.id=m.to_agent WHERE a.project=? AND m.state IN ('queued','delivering')", (pid,)):
        return True, "pending messages"
    if s.one("SELECT 1 n FROM jobs WHERE project=? AND state IN ('queued','running','stopping')", (pid,)):
        return True, "running sb jobs"
    if s.one("SELECT 1 n FROM decisions WHERE project=? AND state='open' AND blocking=1", (pid,)):
        return True, "open blocking attestation"
    if spawner.SWEEPS.has_running(pid):
        return True, "running sweep"
    return False, None


def _project_lead_id(hub, pid):
    """Authoritative lead agent id for `pid` across collapse/wake (never promotes a worker because the lead collapsed)."""
    if not pid:
        return None
    proj = hub.s.project(pid) if hasattr(hub.s, "project") else None
    if proj and proj.get("lead"):
        return proj["lead"]
    for v in archived(hub.s).values():
        if v.get("project") == pid and v.get("is_lead"):
            return v.get("id")
    return hub.lead_of(pid) if hasattr(hub, "lead_of") else None


def pinned_roles(store, pid, aid, *, proj=None, stored_all=None):
    """Return explicitly toggled-ON project roles for `aid` on `pid` (never 'auto' fallbacks)."""
    if not pid or not aid:
        return []
    p = proj if proj is not None else (store.project(pid) if hasattr(store, "project") else None)
    if isinstance(stored_all, dict):
        stored = stored_all.get(pid) or {}
    else:
        stored = (store.setting(nodes.SETTING, {}) or {}).get(pid) or {}
    stored = stored if isinstance(stored, dict) else {}
    roles = []
    # Lead toggled ON: matches projects.lead, or nodes[pid]['lead']['agent'] when projects.lead is unset/gone.
    p_lead = p.get("lead") if p else None
    p_lead_live = None
    if p_lead:
        la = store.agent(p_lead) if hasattr(store, "agent") else None
        if la and not la.get("gone") and la.get("project") == pid:
            p_lead_live = p_lead
    s_lead = stored["lead"].get("agent") if isinstance(stored.get("lead"), dict) else None
    if aid == p_lead_live or (p_lead_live is None and aid in (p_lead, s_lead)):
        roles.append("lead")
    for role in nodes.SEATS:
        if role == "lead":
            continue
        if isinstance(stored.get(role), dict) and stored[role].get("agent") == aid:
            roles.append(role)
    if stored.get(nodes.ILLUSTRATOR) == aid:
        roles.append("illustrator")
    return roles


def role_pinned_agents(hub, project=None):
    """Return live CLI agents currently exempt from idle collapse because a project role is toggled ON."""
    stored_all = hub.s.setting(nodes.SETTING, {}) or {}
    projs = {}
    out = []
    for a in hub.s.agents():
        if a.get("gone") or a.get("provider") not in discovery.AGENT_CLIS or a.get("mode") == "observed":
            continue
        aid, pid = a["id"], a.get("project")
        if not pid or (project and pid != project):
            continue
        if pid not in projs:
            projs[pid] = hub.s.project(pid) if hasattr(hub.s, "project") else None
        roles = pinned_roles(hub.s, pid, aid, proj=projs[pid], stored_all=stored_all)
        if roles:
            out.append({"id": aid, "project": pid, "roles": roles})
    return out


def candidates(hub, *, project=None, now_s=None):
    """Identify live agents eligible to collapse cleanly (role-pinned agents are exempt; unpinned/auto collapse when idle)."""
    now_s = time.time() if now_s is None else float(now_s)
    cfg = config(hub.s)
    pinned = set(cfg["pinned"])
    idle_s = cfg["idle_minutes"] * 60.0
    lead_idle_s = cfg["lead_idle_minutes"] * 60.0
    stored_all = hub.s.setting(nodes.SETTING, {}) or {}
    projs = {}
    live = [a for a in hub.s.agents() if not a.get("gone") and a.get("provider") in discovery.AGENT_CLIS]
    leads = {}
    for a in live:
        p = a.get("project")
        if p and p not in leads:
            leads[p] = _project_lead_id(hub, p)
        if p and p not in projs:
            projs[p] = hub.s.project(p) if hasattr(hub.s, "project") else None

    out = []
    for a in live:
        aid, pid = a["id"], a.get("project")
        if project and pid != project:
            continue
        if aid in pinned or a.get("role") == "helper" or a.get("ghost") or a.get("mode") == "observed":
            continue
        if pinned_roles(hub.s, pid, aid, proj=projs.get(pid), stored_all=stored_all):
            continue
        st = hub.t.status(a)["state"] if hasattr(hub, "t") else (a.get("state") or "idle")
        if st == "busy":
            continue
        if hub.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state IN ('queued','delivering')", (aid,)):
            continue
        t = hub.t.term(aid) if hasattr(hub, "t") and hasattr(hub.t, "term") else None
        if t and (t.dialog() or t.background()):
            continue
        age = _agent_idle_seconds(hub, a, now_s)
        is_lead = bool(pid and leads.get(pid) == aid)
        if is_lead:
            busy, _why = _project_has_active_work(hub, pid, live)
            if busy or age < lead_idle_s:
                continue
        else:
            if age < idle_s:
                continue
        out.append({
            "id": aid, "project": pid, "provider": a["provider"], "account": a.get("account"),
            "model": a.get("model"), "is_lead": is_lead, "idle_minutes": round(age / 60.0, 1),
        })
    return out


def collapse_agent(hub, aid, reason="idle auto-collapse"):
    """Losslessly collapse one idle agent out of the live roster/PTY while preserving transcripts & memory on disk."""
    a = hub.s.agent(aid)
    if not a or a.get("gone"):
        return None
    if hasattr(hub, "t") and hub.t.running(aid):
        try:
            hub.t.exit_cli(aid, interrupt=False)
        except Exception:
            pass
    try:
        memory.queue(hub.s, a, "idle-collapse")
    except Exception:
        pass
    is_lead = (_project_lead_id(hub, a["project"]) == aid) if a.get("project") else False
    snap = {
        "id": aid, "project": a.get("project"), "title": a.get("title") or aid,
        "provider": a.get("provider"), "account": a.get("account"), "model": a.get("model"),
        "cwd": a.get("cwd"), "session_id": a.get("session_id"), "role": a.get("role"),
        "is_lead": is_lead, "collapsed_at": now(), "reason": reason,
    }
    _archive_put(hub.s, aid, snap)
    hub.s.set_agent(aid, gone=1, state="stopped", pane=None)
    hub.s.event(aid, "system", f"collapsed cleanly ({reason}); transcript & memory preserved on disk for wake/resume")
    return snap


def run_collapse(hub, *, project=None, dry_run=False, reason="idle collapse", now_s=None):
    cands = candidates(hub, project=project, now_s=now_s)
    if dry_run:
        return {"dry_run": True, "candidates": cands, "collapsed": []}
    done = []
    for c in cands:
        snap = collapse_agent(hub, c["id"], reason=f"{reason} ({c['idle_minutes']}m idle)")
        if snap:
            done.append(snap)
    return {"dry_run": False, "candidates": cands, "collapsed": done}


def stale_config(store):
    saved = store.setting(SETTING_STALE_CFG) or {}
    cfg = dict(STALE_DEFAULTS)
    if isinstance(saved, dict):
        if "enabled" in saved:
            cfg["enabled"] = bool(saved["enabled"])
        if saved.get("stale_days") is not None:
            cfg["stale_days"] = max(1.0, min(float(saved["stale_days"]), 365.0))
    return cfg


def set_stale_config(store, b):
    cfg = stale_config(store)
    if b.get("enabled") is not None:
        cfg["enabled"] = bool(b["enabled"])
    if b.get("stale_days") is not None:
        v = float(b["stale_days"])
        if not (1.0 <= v <= 365.0):
            raise ValueError("stale_days must be between 1 and 365")
        cfg["stale_days"] = v
    store.set_setting(SETTING_STALE_CFG, cfg)
    return stale_config(store)


def _open_counts_by_project(store, *, project=None, exclude=()):
    excl = set(exclude or ())
    by_proj = {}
    for r in store.q("SELECT COALESCE(project,'(none)') p, COUNT(*) n FROM work WHERE status IN ('todo','doing','blocked') GROUP BY p"):
        p = r["p"]
        if (project and p != project) or p in excl:
            continue
        by_proj.setdefault(p, {"work": 0, "queue": 0, "queue_running": 0})["work"] = int(r["n"])
    try:
        queues.init(store)
        for r in store.q("SELECT project p, state, COUNT(*) n FROM project_queue WHERE state IN ('queued','claimed','running','paused') GROUP BY project, state"):
            p = r["p"]
            if (project and p != project) or p in excl:
                continue
            row = by_proj.setdefault(p, {"work": 0, "queue": 0, "queue_running": 0})
            row["queue"] += int(r["n"])
            if r["state"] == "running":
                row["queue_running"] += int(r["n"])
    except Exception:
        pass
    return {
        "work": sum(v["work"] for v in by_proj.values()),
        "queue": sum(v["queue"] for v in by_proj.values()),
        "queue_running": sum(v["queue_running"] for v in by_proj.values()),
        "by_project": dict(sorted(by_proj.items())),
    }


def collapse_stale_queues(hub, *, days=None, project=None, exclude_projects=None, dry_run=False, now_s=None, reason=None):
    """Auto-collapse untouched >N-day open work items -> dropped and non-running project_queue items -> cancelled.

    Preserves 100% of rows in SQLite for `--all` audit history (never DELETEs), never touches running queue
    items or items linked to a live sb job, and respects future `review_after` deferrals.
    """
    now_s = time.time() if now_s is None else float(now_s)
    cfg = stale_config(hub.s)
    stale_days = float(cfg["stale_days"] if days is None else days)
    if stale_days <= 0:
        raise ValueError("days must be > 0")
    cutoff = now_s - stale_days * 86400.0
    excl = set(exclude_projects or ())
    ts = now()
    note = (reason or f"auto-collapsed: untouched >{stale_days:g}d; preserved in --all history").strip()
    before = _open_counts_by_project(hub.s, project=project, exclude=excl)

    # 1. Stale open work items (todo / doing / blocked)
    w_rows = hub.s.q("SELECT * FROM work WHERE status IN ('todo','doing','blocked') ORDER BY id")
    dropped_work = []
    for w in w_rows:
        p = w.get("project") or "(none)"
        if (project and w.get("project") != project) or p in excl:
            continue
        if w.get("review_after") and (epoch(w["review_after"]) or 0.0) > now_s:
            continue
        t_upd = epoch(w.get("updated_at") or w.get("created_at")) or 0.0
        t_cre = epoch(w.get("created_at")) or t_upd
        if not t_upd or t_upd >= cutoff or t_cre >= cutoff:
            continue
        dropped_work.append({
            "id": w["id"], "project": w.get("project"), "status": w["status"],
            "title": w["title"], "updated_at": w.get("updated_at"),
        })
        if not dry_run:
            line = f"[{ts[:16].replace('T', ' ')} hub] {note}"
            detail = ((w.get("detail") or "") + "\n" + line).strip()[-4000:]
            hub.s.x(
                "UPDATE work SET status='dropped', detail=?, done_at=?, review_after=NULL, updated_at=? WHERE id=?",
                (detail, ts, ts, int(w["id"])),
            )

    # 2. Stale non-running project_queue items (queued / paused / claimed without a live sb job)
    queues.init(hub.s)
    live_jobs = {
        r["id"] for r in hub.s.q("SELECT id FROM jobs WHERE state IN ('queued','running','stopping')")
    }
    q_rows = hub.s.q(
        "SELECT * FROM project_queue WHERE state IN ('queued','paused','claimed') ORDER BY project, id"
    )
    cancelled_queue = []
    for q in q_rows:
        p = q.get("project")
        if (project and p != project) or p in excl:
            continue
        if q.get("job_id") and q["job_id"] in live_jobs:
            continue
        if q.get("review_after") and (epoch(q["review_after"]) or 0.0) > now_s:
            continue
        t_upd = epoch(q.get("updated_at") or q.get("created_at")) or 0.0
        t_cre = epoch(q.get("created_at")) or t_upd
        if not t_upd or t_upd >= cutoff or t_cre >= cutoff:
            continue
        cancelled_queue.append({
            "id": q["id"], "project": p, "state": q["state"],
            "title": q["title"], "updated_at": q.get("updated_at"),
        })
        if not dry_run:
            queues.transition(hub.s, p, q["id"], "cancel", {"reason": note}, actor="hub")

    after = before if dry_run else _open_counts_by_project(hub.s, project=project, exclude=excl)
    if not dry_run and (dropped_work or cancelled_queue):
        hub.s.event(
            None, "system",
            f"stale-queue auto-collapse (>{stale_days:g}d): dropped {len(dropped_work)} work, "
            f"cancelled {len(cancelled_queue)} queue items (100% preserved in --all history)",
        )
    return {
        "dry_run": bool(dry_run),
        "stale_days": stale_days,
        "cutoff": iso_from_epoch(cutoff),
        "before": before,
        "after": after,
        "dropped_work": dropped_work,
        "cancelled_queue": cancelled_queue,
    }


def stale_tick(hub, now_s=None, *, force=False):
    """Periodic >7d stale work/queue auto-collapse tick (runs independently of idle_collapse.enabled)."""
    global _LAST_STALE_TICK
    now_s = time.time() if now_s is None else float(now_s)
    cfg = stale_config(hub.s)
    if not cfg["enabled"]:
        return None
    if not force and (now_s - _LAST_STALE_TICK) < STALE_TICK_EVERY_S:
        return None
    _LAST_STALE_TICK = now_s
    return collapse_stale_queues(hub, days=cfg["stale_days"], dry_run=False, now_s=now_s)


def tick(hub, now_s=None):
    """Periodic tick: runs permanent >7d stale-queue auto-collapse, plus idle-agent collapse when enabled."""
    stale_tick(hub, now_s=now_s)
    cfg = config(hub.s)
    if not cfg["enabled"]:
        return []
    return run_collapse(hub, dry_run=False, reason="idle auto-collapse", now_s=now_s)["collapsed"]


def wake_project_lead(hub, pid, *, agent_id=None, providers=None, governor=None,
                      usage_override=None, accounts_override=None):
    """Deterministically wake/respawn a collapsed agent or project orchestrator on the highest-headroom account."""
    gov = governor or quota.GOVERNOR
    arc = archived(hub.s)
    snap = None
    if agent_id and agent_id in arc:
        snap = arc[agent_id]
    elif pid:
        # Prefer configured project lead if archived, else most recently collapsed lead, else any collapsed agent
        proj = hub.s.project(pid) if hasattr(hub.s, "project") else None
        cfg_lead = proj.get("lead") if proj else None
        if cfg_lead and cfg_lead in arc and arc[cfg_lead].get("project") == pid:
            snap = arc[cfg_lead]
        else:
            mine = [v for v in arc.values() if v.get("project") == pid]
            mine.sort(key=lambda v: (0 if v.get("is_lead") else 1, v.get("collapsed_at") or ""), reverse=False)
            if mine:
                # Among leads (or non-leads), newest collapsed_at wins
                leads_only = [v for v in mine if v.get("is_lead")]
                pool = leads_only or mine
                pool.sort(key=lambda v: v.get("collapsed_at") or "", reverse=True)
                snap = pool[0]

    if providers is not None:
        provider_ban.check_providers(providers, hub, action="sb collapse wake")
    snap_prov = snap.get("provider") if snap else None
    allowed_pool = provider_ban.filter_allowed(quota.POOL_PROVIDERS, hub)
    provs = quota.parse_providers(providers=providers, hub=hub, reject_banned=True, action="sb collapse wake") or (
        (snap_prov,) if snap_prov and snap_prov in allowed_pool else allowed_pool
    )
    lres = gov.lease(
        hub, providers=provs, count=1, ttl_s=120, holder=f"wake:{pid or agent_id}",
        usage_override=usage_override, accounts_override=accounts_override,
    )
    if not lres.get("ok"):
        raise PermissionError(f"cannot wake {agent_id or pid}: {lres['action']} ({lres['guidance']})")
    lease = lres["leases"][0]
    chosen_acct = lease["account"]
    chosen_prov = lease["provider"]
    try:
        if snap and hub.s.agent(snap["id"]):
            aid = snap["id"]
            # If account/provider changed on Antigravity (separate DB per account), start fresh session with preserved memory
            fresh_sid = (chosen_prov != snap.get("provider") or
                         (chosen_prov == "antigravity" and chosen_acct != snap.get("account")))
            upd = {"gone": 0, "state": "idle", "provider": chosen_prov, "account": chosen_acct, "paused": 0}
            if chosen_prov != snap.get("provider"):
                upd["model"] = spawner._pick_model(chosen_prov, snap.get("model"))
            if fresh_sid:
                upd["session_id"] = None
            hub.s.set_agent(aid, **upd)
            _archive_pop(hub.s, aid)
            hub.s.event(aid, "system",
                        f"woken on demand on {chosen_acct} ({chosen_prov}, min_left={lease['bottleneck_left_pct']}%)")
            return {"ok": True, "woken": True, "resumed": not fresh_sid, "agent": hub.agent_view(hub.s.agent(aid)),
                    "chosen_account": chosen_acct, "chosen_provider": chosen_prov,
                    "bottleneck_left_pct": lease["bottleneck_left_pct"]}
        # No archived lead snapshot exists: spawn a fresh lead via hub.create_agent on highest-headroom account
        model = spawner._pick_model(chosen_prov)
        view = hub.create_agent({
            "project": pid, "provider": chosen_prov, "account": chosen_acct,
            "model": model, "title": f"{pid}-lead", "permission_mode": "auto", "from": "owner",
        })
        hub.s.upsert_project({"id": pid, "lead": view["id"]})
        hub.s.event(view["id"], "system",
                    f"respawned orchestrator on demand on {chosen_acct} ({chosen_prov}, min_left={lease['bottleneck_left_pct']}%)")
        return {"ok": True, "woken": True, "resumed": False, "agent": view,
                "chosen_account": chosen_acct, "chosen_provider": chosen_prov,
                "bottleneck_left_pct": lease["bottleneck_left_pct"]}
    finally:
        gov.release(lease["lease_id"])


def status(hub, project=None):
    return {
        "config": config(hub.s),
        "stale_queue": stale_config(hub.s),
        "role_pinned": role_pinned_agents(hub, project=project),
        "candidates": candidates(hub, project=project),
        "collapsed": [v for v in archived(hub.s).values() if not project or v.get("project") == project],
    }
