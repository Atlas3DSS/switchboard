"""Fleet controls for the Switchboard chat: one message to every active agent (broadcast, wrap-up), an executive
brief of what active and recently active agents are doing, and the owner's master work queue.

A broadcast is one ordinary message per agent (exactly-once, typed when that agent's composer is empty and idle),
grouped under a broadcast id so the replies can be read together. Only the owner, or the Switchboard chat acting
for them, may broadcast; an agent reaches other agents one at a time with `sb send`.
"""
import json
import os
import re
import threading
import time

from . import collar, discovery, shared
from .store import epoch, new_id, now

WORK_STATUS = ("todo", "doing", "blocked", "done", "dropped")
WORK_OPEN = ("todo", "doing", "blocked")
STALE_DAYS = 2  # an open item untouched this long is put to its agent
NUDGE_EVERY_S = 86400  # at most one work-queue check per agent per day
NUDGE = ("Switchboard work-queue check: these open items are yours and have not been touched for {days}+ days:\n{items}\n"
         "Items untouched for 7+ days auto-collapse to dropped (preserved in --all history). For each one: "
         "`sb work done <n>` if finished, `sb work drop <n> --note \"why\"` if stale/no longer active, or only "
         "`sb work set <n> --note \"concrete next step\"` if genuinely active right now (do not keep dormant backlog alive). "
         "Then carry on; no reply needed.")
FINAL = ("done", "failed", "interrupted")
BROADCAST_MAX_S = 86400  # a broadcast nobody finishes answering is closed after a day

WRAPUP = (
    "Wrap up for now. Bring your work to a safe stopping point: finish or cleanly pause the step you are on and "
    "start nothing new. Leave long-running jobs running in systemd units only on purpose (say which), stop the rest. "
    "Commit or stash work in progress with a clear message, and write what the next session needs into the "
    "project's handoff notes (`sb note \"...\"` for a one-liner). Put everything unfinished on the master work "
    "queue with `sb work add \"...\"` and mark what you finished with `sb work done <n>` (`sb work` lists it). "
    "Then end your turn with exactly this, short:\n"
    "STATUS: stopped | still running (what, where)\n"
    "DONE: ...\n"
    "LEFT: ...\n"
    "NEEDS OWNER: ... (or none)")


def _ago(iso):
    t = epoch(iso)
    if not t:
        return "never"
    s = max(0, time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def _clip(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + " …"


# ---------- broadcast ----------
def active_agents(hub, project=None, only=None):
    """Who a broadcast reaches: every live Claude/Codex terminal, tmux pane session or headless turn. Never the
    Switchboard chat, a paused agent or a plain shell; a stopped terminal is not woken up."""
    turns = {r["to_agent"] for r in hub.r.running_turns()}
    out = []
    for a in hub.s.agents():
        if a.get("role") == "desk" or a["provider"] not in discovery.AGENT_CLIS or a["paused"]:
            continue
        if project and a["project"] != project:
            continue
        if only is not None:
            if a["id"] in only:
                out.append(a)
        elif hub.t.running(a["id"]) or a["id"] in turns or (a["mode"] == "observed" and a.get("pane")):
            out.append(a)
    return out


def broadcast(hub, b):
    frm = b.get("from") or "owner"
    if frm != "owner":
        raise PermissionError("only the owner messages every agent at once; "
                              "use sb send <agent>")
    kind = "wrapup" if b.get("wrapup") else "message"
    text = (b.get("body") or "").strip()
    if kind == "message" and not text:
        raise ValueError("body is required")
    if b.get("idem"):
        row = hub.s.one("SELECT * FROM broadcasts WHERE idem=?", (b["idem"],))
        if row:
            return {**broadcast_view(hub, row), "duplicate": True}
    project = b.get("project") or None
    if project and not hub.s.project(project):
        raise ValueError(f"unknown project {project}")
    only = b.get("agents") or None
    raw_targets = active_agents(hub, project, set(only) if only else None)
    if only:
        missing = set(only) - {a["id"] for a in raw_targets}
        if missing:
            raise ValueError(f"not a Claude/Codex agent that can take messages: {', '.join(sorted(missing))}")
    targets, skipped_locked = [], []
    for a in raw_targets:
        try:
            collar.check_inbound(hub, None, a["id"], is_owner=True, text=text or kind)
        except PermissionError:
            skipped_locked.append({"agent": a["id"], "reason": collar.LOCK_REFUSAL})
            continue
        targets.append(a)
    if not targets:
        if skipped_locked:
            raise PermissionError(
                f"{collar.LOCK_REFUSAL} (skipped locked panels: {', '.join(x['agent'] for x in skipped_locked)})"
            )
        raise ValueError("no active agents" + (f" on project {project}" if project else "") +
                         " (only running terminals are reached; stopped ones are not woken up)")
    body = (WRAPUP + (f"\n\nAlso from the owner: {text}" if text else "")) if kind == "wrapup" else text
    who = f"all {len(targets)} active agents" + (f" on {project}" if project else "")
    body = f"[Owner to {who}, via Switchboard{' (wrap-up)' if kind == 'wrapup' else ''}]\n{body}"
    bid = new_id("b")
    sent = []
    delivered_targets = []
    with collar._COLLAR_LOCK:
        with hub.s.tx():  # the ledger row and every message, or none of them
            row = hub.s.one("SELECT * FROM broadcasts WHERE idem=?", (b["idem"],)) if b.get("idem") else None
            if not row:
                for a in targets:
                    try:
                        collar.check_inbound(hub, None, a["id"], is_owner=True, text=body)
                    except PermissionError:
                        skipped_locked.append({"agent": a["id"], "reason": collar.LOCK_REFUSAL})
                        continue
                    m, _ = hub.s.enqueue(a["id"], body, frm="owner", idem=f"{bid}:{a['id']}", hop=1)
                    sent.append({"agent": a["id"], "message": m["id"]})
                    delivered_targets.append(a)
                if not sent:
                    raise PermissionError(
                        f"{collar.LOCK_REFUSAL} (skipped locked panels: {', '.join(x['agent'] for x in skipped_locked)})"
                    )
                hub.s.x("INSERT INTO broadcasts(id,idem,kind,body,from_agent,project,close,messages,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)", (bid, b.get("idem") or bid, kind, text, frm, project,
                                                     int(bool(b.get("close"))), json.dumps(sent), now()))
    if row:
        return {**broadcast_view(hub, row), "duplicate": True}
    for a in delivered_targets:
        with collar._COLLAR_LOCK:
            if collar.is_locked(hub, a["id"]):
                continue
            if b.get("interrupt") and hub.t.running(a["id"]) and hub.t.term(a["id"]).view()[1]:
                hub.t.term(a["id"]).write("\x1b")  # Esc: stop the current step so the message lands now
                hub.s.event(a["id"], "system", f"interrupted by the owner's broadcast {bid}")
    res = {**broadcast_view(hub, hub.s.one("SELECT * FROM broadcasts WHERE id=?", (bid,))), "duplicate": False}
    if skipped_locked:
        res["skipped_locked"] = skipped_locked
    return res


def broadcast_view(hub, row, clip=None, *, viewer=None, viewer_verified=False):
    closed = set(json.loads(row["closed"] or "[]"))
    out = []
    any_redacted = False
    for r in json.loads(row["messages"] or "[]"):
        m = hub.s.message(r["message"]) or {}
        red = collar.is_redacted(hub, r["agent"], viewer, verified=viewer_verified)
        if red:
            any_redacted = True
            reply = collar.REDACTED_MARKER if (m.get("reply") or "") else ""
            err = collar.REDACTED_MARKER if m.get("error") else None
        else:
            raw_reply = m.get("reply") or ""
            reply = _clip(raw_reply, clip) if clip else raw_reply
            err = m.get("error")
        entry = {"agent": r["agent"], "message": r["message"], "state": m.get("state", "failed"),
                 "reply": reply, "error": err, "closed": r["agent"] in closed}
        if red:
            entry["redacted"] = True
        out.append(entry)
    frm_red = (
        row.get("from_agent") not in (None, "owner", "system")
        and collar.is_redacted(hub, row["from_agent"], viewer, verified=viewer_verified)
    )
    body = row["body"]
    if body and (any_redacted or frm_red):
        body = collar.REDACTED_MARKER
    res = {"id": row["id"], "kind": row["kind"], "body": body, "from": row["from_agent"],
           "project": row["project"], "close": bool(row["close"]), "created_at": row["created_at"],
           "finished_at": row["finished_at"], "agents": out,
           "replied": sum(1 for x in out if x["state"] == "done"), "total": len(out)}
    if any_redacted or frm_red:
        res["redacted"] = True
    return res


def broadcasts(hub, hours=24, clip=None, *, viewer=None, viewer_verified=False):
    since = time.time() - hours * 3600
    rows = hub.s.q("SELECT * FROM broadcasts ORDER BY created_at DESC LIMIT 20")
    return [broadcast_view(hub, r, clip, viewer=viewer, viewer_verified=viewer_verified)
            for r in rows if epoch(r["created_at"]) >= since or not r["finished_at"]]


def tick(hub):
    """Close terminals that asked to be closed once they have answered; finish broadcasts and tell the owner."""
    for row in hub.s.q("SELECT * FROM broadcasts WHERE finished_at IS NULL"):
        v = broadcast_view(hub, row)
        closed = set(json.loads(row["closed"] or "[]"))
        for x in v["agents"]:
            aid = x["agent"]
            if row["close"] and x["state"] == "done" and aid not in closed and hub.t.running(aid) \
                    and not hub.t.busy(aid):
                closed.add(aid)
                hub.s.event(aid, "system", f"closed after answering the owner's wrap-up {row['id']}")
                threading.Thread(target=hub.t.exit_cli, args=(aid,), daemon=True).start()
        if closed != set(json.loads(row["closed"] or "[]")):
            hub.s.x("UPDATE broadcasts SET closed=? WHERE id=?", (json.dumps(sorted(closed)), row["id"]))
        if all(x["state"] in FINAL for x in v["agents"]) or time.time() - epoch(row["created_at"]) > BROADCAST_MAX_S:
            hub.s.x("UPDATE broadcasts SET finished_at=? WHERE id=?", (now(), row["id"]))
            bad = [x["agent"] for x in v["agents"] if x["state"] != "done"]
            what = "Wrap-up" if row["kind"] == "wrapup" else "Broadcast"
            hub.notify(None, f"{what}: {v['replied']}/{v['total']} agents answered"
                       + (f" (no answer: {', '.join(bad)})" if bad else "") + ".",
                       kind="broadcast", level="info", idem=f"broadcast:{row['id']}")


# ---------- brief ----------
def brief(hub, hours=24, *, viewer=None, viewer_verified=False):
    """Agents running now or active in the last `hours`, with what each was last asked and said, plus broadcast
    replies, the work queue, open decisions and what is waiting on the owner. `text` is what `sb brief` prints."""
    since = time.time() - hours * 3600
    agents = []
    for a in hub.s.agents():
        if a.get("role") == "desk" or a["provider"] not in discovery.AGENT_CLIS or a.get("ghost"):
            continue
        st = hub.t.status(a)
        live = st["running"] or (a["mode"] == "observed" and a.get("pane"))
        last = max(epoch(a["last_activity"]), epoch(a.get("last_reply_at")))
        if not live and last < since:
            continue
        col = collar.get_collar(hub, a["id"])
        sealed_or_locked = (col["mode"] in collar.SEALED_MODES) or bool(col["logic_only_lock"])
        if collar.is_redacted(hub, a["id"], viewer, verified=viewer_verified):
            asked, said = collar.REDACTED_MARKER, collar.REDACTED_MARKER
        else:
            asked, said = shared.last_exchange(hub.transcript_of(a), a["provider"], asked_max=300, said_max=900)
        agents.append({"id": a["id"], "title": a["title"], "project": a["project"], "model": a["model"],
                       "account": a["account"], "state": st["state"] if st["running"] else a["state"],
                       "running": bool(live), "last_activity": a["last_activity"], "_last": last,
                       "waiting": None if sealed_or_locked else hub.t.waiting.get(a["id"]), "asked": asked, "said": said,
                       "queued": hub.s.one("SELECT COUNT(*) n FROM messages WHERE to_agent=? AND state='queued'",
                                           (a["id"],))["n"]})
    agents.sort(key=lambda x: -x.pop("_last"))
    pids = []
    for x in agents:
        if x["project"] not in pids:
            pids.append(x["project"])
    projects = []
    for pid in pids:
        p = hub.s.project(pid) or {"id": pid, "name": pid, "next_step": ""}
        projects.append({"id": pid, "name": p["name"], "next_step": p.get("next_step") or "",
                         "agents": [x for x in agents if x["project"] == pid]})
    work = work_list(hub, status="open", viewer=viewer, viewer_verified=viewer_verified)["items"]
    done = [w for w in work_list(hub, status="all", viewer=viewer, viewer_verified=viewer_verified)["items"]
            if w["status"] == "done" and epoch(w["done_at"]) >= since]
    failed = []
    for f in hub.s.q("SELECT id,to_agent,from_agent,error,created_at FROM messages WHERE state IN ('failed','held') "
                     "AND created_at>=? ORDER BY created_at DESC LIMIT 10",
                     (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since)),)):
        f = dict(f)
        red_f = collar.is_redacted(hub, f.get("to_agent"), viewer, verified=viewer_verified) or (
            f.get("from_agent") and f["from_agent"] not in ("owner", "system")
            and collar.is_redacted(hub, f["from_agent"], viewer, verified=viewer_verified)
        )
        if red_f and f.get("error"):
            f["error"] = collar.REDACTED_MARKER
        f.pop("from_agent", None)
        failed.append(f)
    decisions = []
    for d in hub.s.decisions(open_only=True):
        d = dict(d)
        if d.get("agent") and collar.is_redacted(hub, d["agent"], viewer, verified=viewer_verified):
            d["question"] = collar.REDACTED_MARKER
            if d.get("options"):
                d["options"] = []
        decisions.append(d)
    needs = []
    for n in hub.notifications()["items"]:
        if n["level"] != "need":
            continue
        n = dict(n)
        if n.get("agent") and collar.is_redacted(hub, n["agent"], viewer, verified=viewer_verified):
            n["text"] = collar.REDACTED_MARKER
        needs.append(n)
    out = {"ts": now(), "hours": hours, "projects": projects,
           "broadcasts": broadcasts(hub, hours, clip=900, viewer=viewer, viewer_verified=viewer_verified),
           "work_open": work, "work_done": done, "decisions": decisions,
           "needs": needs, "failed": failed}
    out["text"] = brief_text(out)
    return out


def brief_text(b):
    L = [f"BRIEF {b['ts'][:16].replace('T', ' ')} UTC: agents running now or active in the last {b['hours']:g} h, "
         "busiest projects first"]
    if not b["projects"]:
        L.append("(no agent was active in this window)")
    for p in b["projects"]:
        L.append(f"\nPROJECT {p['id']} - {p['name']}" + (f" (next step: {_clip(p['next_step'], 140)})"
                                                            if p["next_step"] else ""))
        for a in p["agents"]:
            st = ("working" if a["state"] == "busy" else a["state"]) if a["running"] else "not running"
            L.append(f"  * {a['id']} [{st}, {a['model'] or 'default model'}, active {_ago(a['last_activity'])}"
                     + (f", {a['queued']} message(s) queued" if a["queued"] else "") + "]")
            if a["waiting"]:
                L.append(f"    WAITING FOR THE OWNER IN ITS TERMINAL: {a['waiting']}")
            L.append(f"    asked: {a['asked'] or '(nothing yet)'}")
            L.append(f"    said:  {a['said'] or '(nothing yet)'}")
    for x in b["broadcasts"]:
        what = "WRAP-UP" if x["kind"] == "wrapup" else "BROADCAST"
        L.append(f"\n{what} {x['id']} ({_ago(x['created_at'])}, {x['replied']}/{x['total']} answered"
                 + (", closing terminals after they answer" if x["close"] else "")
                 + (f"): {_clip(x['body'], 160)}" if x["body"] else ")"))
        for a in x["agents"]:
            if a["state"] == "done":
                L.append(f"  - {a['agent']}{' (closed)' if a['closed'] else ''}: {a['reply'] or '(empty reply)'}")
            else:
                L.append(f"  - {a['agent']}: no answer yet ({a['state']}{': ' + a['error'] if a['error'] else ''})")
    L.append(f"\nWORK QUEUE ({len(b['work_open'])} open)")
    for w in b["work_open"]:
        L.append("  " + work_line(w))
    if b["work_done"]:
        L.append(f"  done in the window: " + "; ".join(f"#{w['id']} {w['title']}" for w in b["work_done"]))
    if b["decisions"]:
        L.append("\nOPEN DECISIONS FOR THE OWNER")
        for d in b["decisions"]:
            L.append(f"  - {d['id']} ({d['project'] or '-'}, from {d['agent'] or '-'}): {_clip(d['question'], 200)}")
    if b["needs"]:
        L.append("\nIN THE OWNER'S INBOX")
        for n in b["needs"]:
            L.append(f"  - {n['agent'] or '-'}: {_clip(n['text'], 200)}")
    if b["failed"]:
        L.append("\nMESSAGES NOT DELIVERED")
        for m in b["failed"]:
            L.append(f"  - {m['id']} to {m['to_agent']}: {_clip(m['error'], 160)}")
    return "\n".join(L)


# ---------- master work queue ----------
_WORK_SESS_REF_RX = re.compile(r"(?:conversation\s+#|\[#)(\d+)\b")
_WORK_TAG_GROUP_RX = re.compile(r"\[((?:\s*(?:#|n)\d+\s*,?)+)\]")
_WORK_NOTE_AUTHOR_RX = re.compile(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+([^\]]+)\]", re.M)


def _parse_source_agents(raw):
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if not raw:
        return []
    try:
        doc = json.loads(raw)
        return [str(x) for x in doc if x] if isinstance(doc, list) else []
    except (TypeError, ValueError):
        return []


def _work_provenance_info(hub, r):
    """Return `(agents_set, has_unresolved_citation)` for work row `r` (F14b)."""
    agents = set(_parse_source_agents(r.get("source_agents")))
    cb = r.get("created_by")
    if cb and cb not in ("owner", "system", "hub"):
        agents.add(cb)
    unresolved = False
    detail = r.get("detail") or ""
    if detail:
        for m in _WORK_NOTE_AUTHOR_RX.finditer(detail):
            who = m.group(1).strip()
            if who and who not in ("owner", "system", "hub"):
                agents.add(who)
        sids = {int(m.group(1)) for m in _WORK_SESS_REF_RX.finditer(detail)}
        nids = set()
        for grp in _WORK_TAG_GROUP_RX.findall(detail):
            for tok in re.findall(r"(?:#|n)\d+", grp):
                if tok.startswith("#"):
                    sids.add(int(tok[1:]))
                elif tok.startswith("n"):
                    nids.add(int(tok[1:]))
        for sid in sids:
            try:
                sr = hub.s.one("SELECT agent FROM memory_sessions WHERE id=?", (sid,))
                if sr and sr.get("agent"):
                    agents.add(sr["agent"])
                elif not sr:
                    unresolved = True
            except Exception:
                unresolved = True
        for nid in nids:
            try:
                nr = hub.s.one("SELECT agent FROM notes WHERE id=?", (nid,))
                if nr and nr.get("agent") and nr["agent"] not in ("owner", "system", "hub"):
                    agents.add(nr["agent"])
                elif not nr:
                    unresolved = True
            except Exception:
                unresolved = True
    return agents, unresolved


def _work_provenance_agents(hub, r):
    """Collect agent IDs whose conversations or notes contributed to work row `r` (F14b)."""
    agents, _ = _work_provenance_info(hub, r)
    return agents


def _work_row(r):
    return {**r, "open": r["status"] in WORK_OPEN}


def _project_work_row(hub, r, *, viewer=None, viewer_verified=False):
    """Apply viewer-aware collar redaction to conversation/agent-derived `work.detail` (F14b)."""
    w = _work_row(r)
    if w.get("detail"):
        prov, unresolved = _work_provenance_info(hub, w)
        # F14b: ALWAYS mask unresolved citations whenever any collar is active, even if source_agents is non-empty.
        if any(collar.is_redacted(hub, aid, viewer, verified=viewer_verified) for aid in prov) or (
            unresolved and collar.has_any_active(hub)
        ):
            w["detail"] = collar.REDACTED_MARKER
            w["redacted"] = True
    return w


def work_line(w):
    who = ", ".join(x for x in (w["project"], w["agent"] and "agent " + w["agent"]) if x)
    return f"#{w['id']} [P{w['priority']} {w['status']}] {w['title']}" + (f" ({who})" if who else "") + \
        (" [has a check]" if w.get("check_cmd") else "") + \
        (f" - {_clip(w['detail'], 200)}" if w["detail"] else "")


def work_list(hub, project=None, status="open", agent=None, *, viewer=None, viewer_verified=False):
    sql, args = "SELECT * FROM work WHERE 1=1", []
    if project:
        sql += " AND project=?"
        args.append(project)
    if agent:
        sql += " AND agent=?"
        args.append(agent)
    if status == "open":
        sql += f" AND status IN ({','.join('?' * len(WORK_OPEN))})"
        args += WORK_OPEN
    elif status in WORK_STATUS:
        sql += " AND status=?"
        args.append(status)
    elif status != "all":
        raise ValueError(f"status is open, all or one of {', '.join(WORK_STATUS)}")
    sql += (" ORDER BY CASE status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 WHEN 'blocked' THEN 2 WHEN 'done' THEN 3 "
            "ELSE 4 END, priority, CASE WHEN status IN ('done','dropped') THEN -id ELSE id END LIMIT 500")
    items = [_project_work_row(hub, r, viewer=viewer, viewer_verified=viewer_verified) for r in hub.s.q(sql, args)]
    counts = {r["status"]: r["n"] for r in hub.s.q("SELECT status, COUNT(*) n FROM work GROUP BY status")}
    return {"items": items, "counts": counts}


def _check(hub, b):
    out = {}
    if "title" in b:
        out["title"] = " ".join((b["title"] or "").split())
        if not out["title"]:
            raise ValueError("title is required")
        if len(out["title"]) > 300:
            raise ValueError("a title is at most 300 characters; put the rest in detail")
    if "detail" in b:
        out["detail"] = (b["detail"] or "").strip()[:4000]
    if "project" in b:
        out["project"] = b["project"] or None
        if out["project"] and not hub.s.project(out["project"]):
            raise ValueError(f"unknown project {out['project']}")
    if "agent" in b:
        out["agent"] = b["agent"] or None
        if out["agent"] and not hub.s.agent(out["agent"]):
            raise ValueError(f"unknown agent {out['agent']}")
    if "priority" in b and b["priority"] is not None:
        try:
            out["priority"] = int(b["priority"])
        except (TypeError, ValueError):
            raise ValueError("priority is 1 (urgent), 2 or 3")
        if out["priority"] not in (1, 2, 3):
            raise ValueError("priority is 1 (urgent), 2 or 3")
    if "status" in b and b["status"] is not None:
        if b["status"] not in WORK_STATUS:
            raise ValueError(f"status is one of {', '.join(WORK_STATUS)}")
        out["status"] = b["status"]
    if "check" in b and b["check"] is not None:
        out["check_cmd"] = b["check"].strip() or None
        if out["check_cmd"] and len(out["check_cmd"]) > 1000:
            raise ValueError("a check is one command of at most 1000 characters; put anything longer in a script")
    if "review_after" in b:
        from . import orphans
        out["review_after"] = orphans.parse_review_after(b["review_after"])
    return out


CHECK_TIMEOUT_S = 25  # under the CLI's own 30 s: a check is a quick command (a test, a curl, a grep), not a job


def run_check(hub, w):
    """(passed, what it printed) for an item's check: the command an item must pass before it can be marked done.
    'Done' is then something the hub saw, not something an agent said. Run with bash in the project's folder; exit 0 passes."""
    import subprocess
    p = hub.s.project(w["project"]) if w.get("project") else None
    cwd = (hub.project_dir(p) if p else None) or os.path.expanduser("~")
    env = {k: v for k, v in os.environ.items() if k not in ("SB_AGENT", "SB_TURN", "SB_HOP")}
    try:
        r = subprocess.run(["bash", "-c", w["check_cmd"]], capture_output=True, text=True, timeout=CHECK_TIMEOUT_S,
                           cwd=cwd if os.path.isdir(cwd) else None, env=env, stdin=subprocess.DEVNULL)
        out, ok = (r.stdout + r.stderr).strip(), r.returncode == 0
        return ok, (f"exit {r.returncode}" + (": " + out[-400:] if out else ""))
    except subprocess.TimeoutExpired:
        return False, f"no result in {CHECK_TIMEOUT_S} s"
    except OSError as e:
        return False, str(e)


def work_item(hub, wid, *, viewer=None, viewer_verified=False):
    r = hub.s.one("SELECT * FROM work WHERE id=?", (int(wid),))
    if not r:
        raise LookupError(f"work item #{wid}")
    return _project_work_row(hub, r, viewer=viewer, viewer_verified=viewer_verified)


def work_add(hub, b):
    frm = b.get("from") or "owner"
    blen = len(str(b.get("title") or b.get("detail") or "").encode("utf-8"))
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, frm, "work", byte_len=blen)
        w = _check(hub, {"title": b.get("title"), **{k: b[k] for k in ("detail", "project", "agent", "priority", "status",
                                                                        "check", "review_after") if k in b}})
        if "project" not in b:  # an agent's item belongs to its own project
            me = hub.s.agent(frm) if frm != "owner" else None
            w["project"] = me["project"] if me and me.get("role") != "desk" else None
        if w.get("status") in ("done", "dropped"):
            raise ValueError("a new item is todo, doing or blocked")
        srcs = set(_parse_source_agents(b.get("source_agents")))
        if b.get("source_agent") and b["source_agent"] not in ("owner", "system", "hub"):
            srcs.add(str(b["source_agent"]))
        if frm not in ("owner", "system", "hub"):
            srcs.add(frm)
        t = now()
        with hub.s.tx():
            cur = hub.s.x("INSERT INTO work(project,title,detail,status,priority,agent,created_by,created_at,updated_at,"
                          "check_cmd,check_by,review_after,source_agents) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (w.get("project"), w["title"], w.get("detail") or "", w.get("status") or "todo",
                           w.get("priority") or 2, w.get("agent"), frm, t, t, w.get("check_cmd"),
                           frm if w.get("check_cmd") else None, w.get("review_after"), json.dumps(sorted(srcs))))
            wid = cur.lastrowid
        return work_item(hub, wid, viewer=(None if frm in ("owner", "system", "hub") else frm),
                         viewer_verified=(frm not in ("owner", "system", "hub")))


def work_update(hub, wid, b):
    frm = b.get("from") or "owner"
    blen = len(json.dumps(b or {}, default=str).encode("utf-8"))
    collar.check_egress(hub, frm, "work", byte_len=blen)
    raw_pre = hub.s.one("SELECT * FROM work WHERE id=?", (int(wid),))
    if not raw_pre:
        raise LookupError(f"work item #{wid}")
    pre = _work_row(raw_pre)
    base_upd = _check(hub, b)
    if "check_cmd" in base_upd and base_upd["check_cmd"] != pre.get("check_cmd"):
        # whoever set a check, or the owner, may change it: the one who must pass it cannot take it away
        if pre.get("check_cmd") and frm not in ("owner", pre.get("check_by")):
            raise PermissionError(f"#{pre['id']}'s check was set by {pre.get('check_by') or 'the owner'}; "
                                  "only they or the owner change it")
    check_line = None
    check_failed_msg = None
    orig_check_cmd = pre.get("check_cmd")
    orig_project = pre.get("project")
    check_cmd_eff = base_upd.get("check_cmd", orig_check_cmd)
    check_proj_eff = base_upd.get("project", orig_project)
    ran_check = False
    if base_upd.get("status") == "done" and pre["status"] != "done" and check_cmd_eff:
        ok, said = run_check(hub, {**pre, "project": check_proj_eff, "check_cmd": check_cmd_eff})
        ran_check = True
        check_line = f"[{now()[:16].replace('T', ' ')} hub] check {'passed' if ok else 'FAILED'} ({frm} asked for done): {said}"
        if not ok:
            check_failed_msg = f"#{pre['id']} stays {pre['status']}: its check failed ({said}). The check: {check_cmd_eff}"

    # V5-S2-09 + V6-S2-06: perform the entire read-modify-write in one store.tx() and verify check_cmd/project
    # did not change concurrently while run_check() executed.
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, frm, "work", byte_len=blen)
        failed_err = None
        with hub.s.tx():
            raw_cur = hub.s.one("SELECT * FROM work WHERE id=?", (int(wid),))
            if not raw_cur:
                raise LookupError(f"work item #{wid}")
            cur = _work_row(raw_cur)
            if check_failed_msg is not None:
                hub.s.x("UPDATE work SET detail=?, updated_at=? WHERE id=?",
                        (((cur["detail"] or "") + "\n" + check_line).strip()[-4000:], now(), cur["id"]))
                failed_err = check_failed_msg
            else:
                upd = dict(base_upd)
                if "check_cmd" in upd and upd["check_cmd"] != cur.get("check_cmd"):
                    if cur.get("check_cmd") and frm not in ("owner", cur.get("check_by")):
                        raise PermissionError(f"#{cur['id']}'s check was set by {cur.get('check_by') or 'the owner'}; "
                                              "only they or the owner change it")
                    upd["check_by"] = frm if upd["check_cmd"] else None
                if upd.get("status") == "done" and cur["status"] != "done":
                    live_check_cmd = upd.get("check_cmd", cur.get("check_cmd"))
                    live_proj = upd.get("project", cur.get("project"))
                    # V6-S2-06: refuse to mark done if check_cmd or project changed concurrently (including clearing check_cmd).
                    if (
                        cur.get("check_cmd") != orig_check_cmd
                        or cur.get("project") != orig_project
                        or (live_check_cmd and (
                            not ran_check
                            or live_check_cmd != check_cmd_eff
                            or live_proj != check_proj_eff
                        ))
                    ):
                        raise PermissionError(
                            f"#{cur['id']} check_cmd or project changed concurrently; re-run check before marking done"
                        )
                if check_line is not None:
                    upd["detail"] = ((upd.get("detail", cur["detail"]) or "") + "\n" + check_line).strip()[-4000:]
                if b.get("note"):
                    nline = f"[{now()[:16].replace('T', ' ')} {b.get('from') or 'owner'}] {' '.join(b['note'].split())}"
                    upd["detail"] = ((upd.get("detail", cur["detail"]) or "") + "\n" + nline).strip()[-4000:]
                srcs = set(_parse_source_agents(cur.get("source_agents")))
                new_srcs = set(srcs)
                for sa in _parse_source_agents(b.get("source_agents")):
                    if sa not in ("owner", "system", "hub"):
                        new_srcs.add(sa)
                if b.get("source_agent") and b["source_agent"] not in ("owner", "system", "hub"):
                    new_srcs.add(str(b["source_agent"]))
                # V5-S2-04: record contributor on ANY update (including title-only updates) so team/work views redact cleanly.
                if (b.get("note") or upd) and frm not in ("owner", "system", "hub"):
                    new_srcs.add(frm)
                if new_srcs != srcs:
                    upd["source_agents"] = json.dumps(sorted(new_srcs))
                if not upd:
                    return work_item(hub, cur["id"], viewer=(None if frm in ("owner", "system", "hub") else frm),
                                     viewer_verified=(frm not in ("owner", "system", "hub")))
                if "status" in upd and upd["status"] != cur["status"]:
                    upd["done_at"] = now() if upd["status"] in ("done", "dropped") else None
                    if upd["status"] in ("done", "dropped"):
                        upd["review_after"] = None
                upd["updated_at"] = now()
                cols = ", ".join(f"{k}=?" for k in upd)
                hub.s.x(f"UPDATE work SET {cols} WHERE id=?", (*upd.values(), cur["id"]))
        if failed_err is not None:
            raise PermissionError(failed_err)
        return work_item(hub, cur["id"], viewer=(None if frm in ("owner", "system", "hub") else frm),
                         viewer_verified=(frm not in ("owner", "system", "hub")))


def work_nudge(hub, running=None):
    """The queue keeps itself current: an agent whose open items have sat untouched for STALE_DAYS is asked, once a
    day, to close, drop or annotate them (the owner should not be the one clicking Done). Only a running agent is
    asked, about its own items and, when it leads its project, the project's unowned ones. Returns the agents asked."""
    running = running or hub.t.running
    nudged = hub.s.setting("work_nudged", {}) or {}
    cutoff = time.time() - STALE_DAYS * 86400
    use = hub.handoff.cached_usage() if hasattr(hub, "handoff") else None
    asked = []
    for a in hub.s.agents():
        aid = a["id"]
        if a["provider"] not in discovery.AGENT_CLIS or a.get("role") == "helper" or a.get("paused") or not running(aid):
            continue
        if collar.is_locked(hub, aid):
            continue
        if hasattr(hub, "agent_exhausted") and hub.agent_exhausted(a, use=use):
            continue
        if time.time() - (nudged.get(aid) or 0) < NUDGE_EVERY_S:
            continue
        lead = a.get("project") and hub.lead_of(a["project"]) == aid
        now_s = time.time()
        _due = lambda w: epoch(w["updated_at"]) < cutoff and not (w.get("review_after") and epoch(w["review_after"]) > now_s)
        items = [w for w in work_list(hub, agent=aid)["items"] if _due(w)]
        if lead:
            items += [w for w in work_list(hub, project=a["project"])["items"]
                      if not w["agent"] and _due(w)]
        if not items:
            continue
        lines = "\n".join(f"#{w['id']} [{w['status']}, {int((time.time() - epoch(w['updated_at'])) // 86400)}d] "
                          f"{_clip(w['title'], 160)}" for w in sorted(items, key=lambda w: w["id"])[:15])
        ids = ",".join(str(w["id"]) for w in sorted(items, key=lambda w: w["id"])[:15])
        hub.s.enqueue(aid, NUDGE.format(days=STALE_DAYS, items=lines), frm="owner",
                      idem=f"work-nudge:{aid}:{int(time.time() // NUDGE_EVERY_S)}:{ids}")
        nudged[aid] = time.time()
        asked.append(aid)
    if asked:
        hub.s.set_setting("work_nudged", {k: v for k, v in nudged.items() if time.time() - v < 7 * 86400})
    return asked


def work_delete(hub, wid, *, actor="owner"):
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, actor, "work", byte_len=0)
        cur = work_item(hub, wid)
        with hub.s.tx():
            hub.s.x("DELETE FROM work WHERE id=?", (cur["id"],))
        return {"ok": True, "id": cur["id"]}
