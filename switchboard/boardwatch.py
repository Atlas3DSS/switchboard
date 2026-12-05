"""Watch the GPU workboard's sight of each host plus deterministic deadlock, lockup, and host-pressure watchdogs.

1. Stale telemetry self-heal (owner, 2026-11-09): enables and runs gpu-workboard-telemetry on reachable stale hosts.
2. Ready-unacquired deadlock detector (DEADLOCK_READY): flags queued workboard jobs sitting ready >120s without acquire().
3. Running-lockup detector (LOCKUP): tracks (state_age, gpu_util_window, pid_cpu_delta, log_mtime_age) and emits ONE alert.
4. Host memory/swap pressure gate with two-sided hysteresis (T_lo pause, T_hi resume): trips admission gate and emits ONE alert.
"""
import json
import re
import time

from . import hosts
from .store import epoch

PAGE_S = 240  # stale this long despite the repair: page the owner
RETRY_S = 120  # between repair attempts while it stays stale
READY_DEADLOCK_S = 120  # queued job eligible/ready without acquire() longer than this -> DEADLOCK_READY
LOCKUP_GRACE_S = 10 * 60  # ignore initial startup/load window before lockup detection
LOCKUP_WINDOW_S = 15 * 60  # zero CPU delta + zero GPU util + silent log for this long -> LOCKUP
LOCKUP_LOG_PROBE_S = 300  # rate-limit journal log-age checks when a running job looks quiet
RAM_PAUSE_MIB = 4096      # T_lo: pause admissions below 4 GiB available RAM
RAM_RESUME_MIB = 8192     # T_hi: resume only above 8 GiB available RAM
RAM_SWAP_CLEAR_MIB = 12288  # ample free RAM clears latched cold-swap pressure
SWAP_PAUSE_PCT = 95.0     # trip when swap >= 95% AND MemAvailable < T_hi
SWAP_RESUME_PCT = 85.0
KEEP_UNITS_RE = re.compile(r"(keeper|watcher|daemon|serve|server|proxy|sync|monitor)", re.I)
UNIT = "gpu-workboard-telemetry"
REPAIR = (f"systemctl --user enable --now {UNIT}.timer >/dev/null 2>&1\n"
          f"systemctl --user start {UNIT}.service >/dev/null 2>&1\n"
          f"echo timer=$(systemctl --user is-enabled {UNIT}.timer 2>&1 | head -1)/"
          f"$(systemctl --user is-active {UNIT}.timer 2>&1 | head -1) "
          f"publish=$(systemctl --user show -p Result --value {UNIT}.service 2>&1 | head -1)\n")


def _notify_project(hub, proj=None):
    """Return a valid project id for hub.notify, falling back to 'switchboard' if seeded or None."""
    if proj and hub.s.project(proj):
        return proj
    return "switchboard" if hub.s.project("switchboard") else None


def stale_hosts(wb, rows):
    """{hub host name: [stale card labels]} for hosts the hub reached on its last probe."""
    stale = {c.get("uuid"): c.get("label") or c.get("uuid") for c in (wb or {}).get("cards") or []
             if c.get("uuid") and c.get("fresh") is False}
    out = {}
    for name, row in rows.items():
        if not row.get("ok"):
            continue  # unreachable is the Fleet panel's own alarm, and nothing can be repaired there
        mine = [stale[g["uuid"]] for g in (row.get("doc") or {}).get("gpus") or [] if g.get("uuid") in stale]
        if mine:
            out[name] = mine
    return out


def check_ready_deadlocks(hub, wb, now=None):
    """Flag queued workboard jobs marked ready for >READY_DEADLOCK_S without acquire() (DEADLOCK_READY, debounced)."""
    now = time.time() if now is None else now
    did = []
    if not wb or wb.get("error"):
        return did
    ready_seen = hub.__dict__.setdefault("_wb_ready_seen", {})
    alerted = hub.__dict__.setdefault("_wb_deadlock_alerted", {})
    by_id = {j.get("id"): j for j in wb.get("jobs") or [] if j.get("id")}
    # Merge workboard-reported deadlock_ready with fallback tracking on wb["jobs"]
    flagged = {}
    for item in ((wb.get("watchdog") or {}).get("deadlock_ready") or []):
        jid = item.get("job_id")
        if jid:
            flagged[jid] = dict(item)
    for jid, j in by_id.items():
        if j.get("status") != "queued":
            ready_seen.pop(jid, None)
            continue
        reason = str(j.get("reason") or "")
        if reason.startswith("ready:"):
            rs = j.get("ready_since")
            if rs is None:
                rs = ready_seen.setdefault(jid, now)
            else:
                ready_seen[jid] = float(rs)
            age = now - float(rs)
            acq = j.get("acquire_attempt")
            if age >= READY_DEADLOCK_S and (acq is None or float(acq) < float(rs)) and jid not in flagged:
                flagged[jid] = {
                    "job_id": jid,
                    "project": j.get("project") or "switchboard",
                    "label": j.get("label") or jid,
                    "target_host": j.get("host") or "?",
                    "ready_seconds": round(age, 1),
                    "decision_reason": reason,
                    "note": j.get("note") or "",
                }
        else:
            ready_seen.pop(jid, None)
    for old_id in [k for k in ready_seen if k not in by_id]:
        ready_seen.pop(old_id, None)
    # Clear recovered deadlocks
    for old_id in [k for k in alerted if k not in flagged]:
        was = alerted.pop(old_id)
        hub.notify(None, f"DEADLOCK_READY cleared for {old_id} ({was.get('label')}) after "
                   f"{int(now - was['since'])}s.", level="info", kind="watchdog",
                   project=_notify_project(hub, was.get("project")))
        did.append(("deadlock_cleared", old_id))
    # Emit ONE debounced alert per stalled ready job
    for jid, item in flagged.items():
        if jid in alerted:
            continue
        raw_proj = item.get("project") or "switchboard"
        proj = _notify_project(hub, raw_proj)
        label = item.get("label") or jid
        host = item.get("target_host") or "?"
        age_s = int(item.get("ready_seconds") or READY_DEADLOCK_S)
        note = f" [{item['note']}]" if item.get("note") else ""
        msg = (f"DEADLOCK_READY: {jid} ({label}, {raw_proj} on {host}){note} has been eligible "
               f"({item.get('decision_reason')}) for {age_s}s without acquire() — check for an unreachable "
               f"private worker guard or stopped worker.")
        hub.notify(None, msg, kind="watchdog", level="need", project=proj, idem=f"deadlock-ready:{jid}")
        hub.s.event("owner", "deadlock_ready", json.dumps({
            "job_id": jid, "project": proj, "label": label, "host": host, "ready_seconds": age_s,
        }))
        alerted[jid] = {"since": now, "project": proj, "label": label}
        did.append(("deadlock_ready", jid))
    return did


def check_host_pressure(hub, cfg, rows, wb=None, now=None):
    """Apply two-sided RAM/swap pressure hysteresis per host; trip admission gate and emit ONE structured alert."""
    now = time.time() if now is None else now
    did = []
    state = hub.__dict__.setdefault("_host_pressure", {})
    wb_hosts = (wb or {}).get("hosts") or {}
    for name, row in rows.items():
        if not row.get("ok") or not row.get("doc"):
            continue
        doc = row["doc"]
        mem = doc.get("memory") or {}
        avail = mem.get("available_mib")
        total = mem.get("total_mib") or 0
        if avail is None or total <= 0:
            continue
        avail = max(0, int(avail))
        swap_total = max(0, int(mem.get("swap_total_mib") or 0))
        swap_used = max(0, int(mem.get("swap_used_mib") or 0))
        swap_pct = (100.0 * swap_used / swap_total) if swap_total > 0 else 0.0
        # Also match workboard host telemetry if present (e.g. hostname vs hub host alias)
        wb_trip = False
        wb_reason = ""
        hname = str(doc.get("hostname") or "").lower()
        for key in (name.lower(), hname):
            wh = wb_hosts.get(key)
            if wh and wh.get("fresh") and wh.get("pressure_tripped"):
                wb_trip = True
                wb_reason = wh.get("pressure_reason") or "workboard pressure tripped"
                break
        cur = state.get(name) or {"tripped": False, "since": None, "reason": ""}
        was = bool(cur["tripped"])
        breaches = []
        if avail < RAM_PAUSE_MIB:
            breaches.append(f"MemAvailable {avail / 1024:.1f} GiB < {RAM_PAUSE_MIB / 1024:.1f} GiB")
        if swap_total > 0 and swap_pct >= SWAP_PAUSE_PCT and avail < RAM_RESUME_MIB:
            breaches.append(f"swap {swap_pct:.0f}% >= {SWAP_PAUSE_PCT:.0f}% with MemAvailable {avail / 1024:.1f} GiB < {RAM_RESUME_MIB / 1024:.1f} GiB")
        if wb_trip and not breaches:
            breaches.append(wb_reason)
        if not was and breaches:
            reason = "; ".join(breaches)
            state[name] = {"tripped": True, "since": now, "reason": reason,
                           "avail_mib": avail, "swap_pct": round(swap_pct, 1)}
            hub.s.event("owner", "host_pressure", json.dumps({
                "host": name, "state": "tripped", "avail_mib": avail, "total_mib": int(total),
                "swap_pct": round(swap_pct, 1), "reason": reason,
            }))
            hub.notify(None, f"HOST_PRESSURE on {name}: {reason}. Pausing new admissions with hysteresis "
                       f"until MemAvailable >= {RAM_RESUME_MIB / 1024:.1f} GiB.",
                       kind="watchdog", level="need", project=_notify_project(hub),
                       idem=f"host-pressure:{name}:{int(now)}")
            did.append(("pressure_tripped", name))
        elif was:
            recovered_ram = avail >= RAM_RESUME_MIB
            recovered_swap = (swap_total == 0) or (swap_pct <= SWAP_RESUME_PCT) or (avail >= RAM_SWAP_CLEAR_MIB)
            if recovered_ram and recovered_swap and not wb_trip:
                dur = int(now - (cur.get("since") or now))
                state[name] = {"tripped": False, "since": None, "reason": "",
                               "avail_mib": avail, "swap_pct": round(swap_pct, 1)}
                hub.s.event("owner", "host_pressure", json.dumps({
                    "host": name, "state": "cleared", "avail_mib": avail,
                    "swap_pct": round(swap_pct, 1), "duration_s": dur,
                }))
                hub.notify(None, f"HOST_PRESSURE cleared on {name} after {dur}s "
                           f"(MemAvailable {avail / 1024:.1f} GiB, swap {swap_pct:.0f}%).",
                           kind="watchdog", level="info", project=_notify_project(hub))
                did.append(("pressure_cleared", name))
            else:
                state[name] = {**cur, "avail_mib": avail, "swap_pct": round(swap_pct, 1),
                               "reason": "; ".join(breaches) if breaches else cur["reason"]}
        else:
            state[name] = {"tripped": False, "since": None, "reason": "",
                           "avail_mib": avail, "swap_pct": round(swap_pct, 1)}
    return did


def _default_log_age_s(hub, cfg, job, now):
    """Return seconds since the job's newest journald line, or None if unavailable."""
    try:
        h = hosts.host(cfg, job["host"])
    except LookupError:
        return None
    import shlex
    cmd = (f"journalctl --user -u {shlex.quote(job['unit'])} -n 1 --no-pager -o short-unix 2>/dev/null "
           f"| awk 'NF{{print $1}}' | tail -1\n")
    rc, out, _ = hosts.run_on(h, cmd, timeout=12)
    if rc != 0 or not out.strip():
        return None
    try:
        ts = float(out.strip().splitlines()[-1].split()[0])
        return max(0.0, now - ts)
    except (ValueError, IndexError):
        return None


def check_running_lockups(hub, cfg, rows, now=None, log_age_fn=None):
    """Track (state_age, gpu_util_window, pid_cpu_delta, log_mtime_age) for running jobs; emit ONE LOCKUP alert."""
    now = time.time() if now is None else now
    log_age_fn = log_age_fn or _default_log_age_s
    did = []
    watch = hub.__dict__.setdefault("_lockup_watch", {})
    running = [dict(r) for r in hub.s.q(
        "SELECT * FROM jobs WHERE state='running' AND adopted=0 AND COALESCE(no_stall_kill,0)=0"
    )]
    alive = {j["id"] for j in running}
    for old_id in [k for k in watch if k not in alive]:
        watch.pop(old_id, None)
    for j in running:
        jid = j["id"]
        if KEEP_UNITS_RE.search(j.get("name") or ""):
            continue
        started = epoch(j.get("started_at"))
        state_age = (now - started) if started else 0.0
        cpu_cur = float(j.get("cpu_s") or 0.0)
        gutil = None
        if j.get("gpu_uuid") and j.get("host") in rows:
            doc = (rows[j["host"]].get("doc") or {})
            for g in doc.get("gpus") or []:
                if g.get("uuid") == j["gpu_uuid"] and g.get("util_pct") is not None:
                    gutil = int(g["util_pct"])
                    break
        tr = watch.get(jid)
        if not tr:
            watch[jid] = {"cpu_s": cpu_cur, "last_active": now, "gpu_window": [gutil] if gutil is not None else [],
                          "log_checked": 0.0, "log_age_s": None, "alerted": False}
            continue
        cpu_delta = max(0.0, cpu_cur - tr["cpu_s"])
        if gutil is not None:
            tr["gpu_window"] = (tr["gpu_window"] + [gutil])[-10:]
        if cpu_delta >= 1.0 or (gutil is not None and gutil >= 2):
            tr["cpu_s"] = cpu_cur
            tr["last_active"] = now
            tr["log_age_s"] = None
            if tr.get("alerted"):
                tr["alerted"] = False
                hub.notify(j.get("agent"), f"LOCKUP cleared: {jid} ({j['name']}) resumed activity.",
                           kind="watchdog", level="info", project=_notify_project(hub, j.get("project")))
                did.append(("lockup_cleared", jid))
            continue
        quiet_s = now - tr["last_active"]
        if state_age < LOCKUP_GRACE_S or quiet_s < LOCKUP_WINDOW_S:
            continue
        if now - tr["log_checked"] >= LOCKUP_LOG_PROBE_S:
            tr["log_checked"] = now
            tr["log_age_s"] = log_age_fn(hub, cfg, j, now)
        log_age = tr["log_age_s"]
        if log_age is not None and log_age < LOCKUP_WINDOW_S:
            tr["last_active"] = max(tr["last_active"], now - log_age)
            continue
        if not tr["alerted"]:
            tr["alerted"] = True
            max_gpu = max(tr["gpu_window"]) if tr["gpu_window"] else None
            gpu_str = f"{max_gpu}%" if max_gpu is not None else "n/a"
            log_str = f"{int(log_age)}s" if log_age is not None else "n/a"
            raw_proj = j.get("project") or "switchboard"
            proj = _notify_project(hub, raw_proj)
            msg = (f"LOCKUP: {jid} ({j['name']} on {j['host']}) outside nominal bounds — "
                   f"state_age={int(state_age / 60)}m, quiet={int(quiet_s / 60)}m, "
                   f"gpu_util_max={gpu_str}, cpu_delta={cpu_delta:.1f}s, log_age={log_str}.")
            hub.notify(j.get("agent"), msg, kind="watchdog", level="need", project=proj,
                       idem=f"running-lockup:{jid}")
            hub.s.event(j.get("agent") or "owner", "running_lockup", json.dumps({
                "job_id": jid, "name": j["name"], "host": j["host"], "state_age_s": round(state_age, 1),
                "quiet_s": round(quiet_s, 1), "gpu_util_window": tr["gpu_window"],
                "cpu_delta_s": round(cpu_delta, 2), "log_mtime_age_s": log_age,
            }))
            did.append(("running_lockup", jid))
    return did


def check(hub, cfg, wb, rows, now=None, run=hosts.run_on):
    """One pass. rows: {host name: {"ok": bool, "doc": probe doc}}. Returns what it did, for the log and the tests."""
    now = time.time() if now is None else now
    state = hub.__dict__.setdefault("_wb_stale", {})
    did = []
    if wb and not wb.get("error"):
        bad = stale_hosts(wb, rows)
        for name in [n for n in state if n not in bad]:
            was = state.pop(name)
            if was.get("paged"):
                hub.notify(None, f"GPU scheduler sees {name} again after {int((now - was['since']) / 60)} min.",
                           level="info", project=_notify_project(hub))
            did.append(("recovered", name))
        byname = {h["name"]: h for h in cfg["hosts"]}
        for name, cards in bad.items():
            st = state.setdefault(name, {"since": now, "tried": 0, "note": ""})
            if now - st["tried"] >= RETRY_S and name in byname:
                st["tried"] = now
                rc, out, err = run(byname[name], REPAIR, timeout=40)
                st["note"] = (out.strip() or err.strip() or f"exit {rc}")[-160:]
                print(f"boardwatch: {name}: {len(cards)} stale card(s); repair: {st['note']}", flush=True)
                did.append(("repair", name))
            if not st.get("paged") and now - st["since"] >= PAGE_S:
                st["paged"] = True
                hub.notify(None, f"GPU scheduler cannot see {name}: {len(cards)} card(s) stale for "
                                 f"{int((now - st['since']) / 60)} min, so nothing can start there. Enabling the telemetry "
                                 f"timer did not fix it ({st['note'] or 'no answer'}).",
                           project=_notify_project(hub), idem=f"wb-stale:{name}:{int(st['since'])}")
                did.append(("paged", name))
        did.extend(check_ready_deadlocks(hub, wb, now=now))
    did.extend(check_host_pressure(hub, cfg, rows, wb=wb, now=now))
    did.extend(check_running_lockups(hub, cfg, rows, now=now))
    return did


def tick(hub, cfg=None):
    from . import jobs
    cfg = cfg or hosts.load_config()
    wb = jobs.placers_view(hub, cfg).get("workboard")
    rows = {r["name"]: {"ok": r["ok"], "doc": json.loads(r["doc"]) if r["doc"] else {}}
            for r in hub.s.q("SELECT name, doc, ok FROM hosts")}
    return check(hub, cfg, wb, rows)
