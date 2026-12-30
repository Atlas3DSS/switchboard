"""The owner's inbox: every open request an agent has filed for the owner, per project (docs/STATUS-REPORTS.md,
section 2, first slice). Two kinds: a decision (`sb ask "question" --options a,b`) and a need (`sb notify "text"`
without --info). A third comes from the hub itself: a terminal sitting on a choice only the owner can make (a
permission or trust dialog) is listed with the dialog's live options, and picking one answers it in the terminal.
An agent files under its own name and project; only the owner, on the page or through the desk (`sb inbox`),
crosses an item off: by answering (a decision or a terminal choice), by acknowledging or replying (a need) or by
dismissing (either). The asking agent is told what the owner did; a terminal choice is simply made.
"""
import time

from . import collar
from .store import epoch, now

NEED_TTL_S = 24 * 3600  # non-decision need notices older than 24h auto-expire
WAITING_GRACE_S = 30  # avoid racing a brand-new waiting notice while a terminal settles
DEFAULT_BLOCK_TIMEOUT_S = 90
MAX_BLOCK_TIMEOUT_S = 3600
MAX_WAIT_CHUNK_S = 25.0


def _wake(hub):
    fn = getattr(hub, "wake_decisions", None)
    if fn:
        fn()


def expire_blocking(hub, now_s=None):
    """Expire open blocking decisions whose deadline passed into detected-erasure state 'ignored'. Returns count."""
    now_s = time.time() if now_s is None else now_s
    rows = hub.s.q("SELECT id, agent, expires_at FROM decisions WHERE state='open' AND expires_at IS NOT NULL")
    cleared = 0
    for r in rows:
        exp = epoch(r.get("expires_at"))
        if not exp or exp > now_s:
            continue
        with collar._COLLAR_LOCK:
            with hub.s.tx():
                cur = hub.s.x(
                    "UPDATE decisions SET state='ignored', answer='timeout', answered_at=?, answered_by='timeout' "
                    "WHERE id=? AND state='open'",
                    (now(), r["id"]),
                )
                if cur.rowcount == 1:
                    hub.ack(where="idem=?", args=(f"decision:{r['id']}",), actor="system")
                    if r.get("agent") and hub.s.agent(r["agent"]):
                        hub.s.event(r["agent"], "system", f"human attestation {r['id']} timed out (IGNORED)")
                    cleared += 1
    if cleared:
        _wake(hub)
    return cleared


def dispatch_paused(store, project=None, agent=None, now_s=None):
    """Return the active open decision holding new dispatches for this project or agent, or None."""
    now_s = time.time() if now_s is None else now_s
    rows = store.q("SELECT id, project, agent, question, expires_at FROM decisions "
                   "WHERE state='open' AND pause_dispatch=1 ORDER BY created_at")
    for r in rows:
        exp = epoch(r.get("expires_at"))
        if exp and exp <= now_s:
            continue
        if project and r.get("project") and r["project"] == project:
            return r
        if agent and r.get("agent") and r["agent"] == agent:
            return r
    return None


def decision_outcome(d):
    """Map a decision row to the 3-state fail-closed human-attestation contract (ANSWERED/IGNORED/CANCELLED or OPEN)."""
    st = d.get("state") or "open"
    base = {
        "id": d["id"],
        "state": st,
        "project": d.get("project"),
        "agent": d.get("agent"),
        "blocking": bool(d.get("blocking")),
        "pause_dispatch": bool(d.get("pause_dispatch")),
        "created_at": d.get("created_at"),
        "expires_at": d.get("expires_at"),
        "answered_at": d.get("answered_at"),
        "answered_by": d.get("answered_by"),
    }
    if st == "open":
        return {**base, "status": "OPEN", "token": None, "choice": None, "reason": None,
                "timed_out": False, "exit_code": None}
    if st == "answered":
        choice = d.get("answer") or ""
        clean = " ".join(choice.splitlines()).strip()
        return {**base, "status": "ANSWERED", "token": f"ANSWERED:{clean}", "choice": choice, "reason": None,
                "timed_out": False, "exit_code": 0}
    if st == "cancelled":
        return {**base, "status": "CANCELLED", "token": "CANCELLED", "choice": None,
                "reason": d.get("answer") or "cancelled", "timed_out": False, "exit_code": 2}
    timed_out = d.get("answered_by") == "timeout" or d.get("answer") == "timeout"
    return {**base, "status": "IGNORED", "token": "IGNORED", "choice": None,
            "reason": d.get("answer") or st, "timed_out": timed_out, "exit_code": 124}


def cancel_decision(hub, did, by="owner", reason=None):
    """Explicitly cancel an open decision (CANCELLED, exit 2) and release any dispatch hold."""
    woke = False
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, by, "decision", byte_len=len(str(reason or "").encode("utf-8")))
        with hub.s.tx():
            d = hub.s.decision(did)
            if not d:
                raise LookupError(did)
            if d["state"] != "open":
                return {"kind": "decision", "id": did, "state": d["state"], "answer": d.get("answer"),
                        "answered_by": d.get("answered_by")}
            if d.get("agent") and hub.s.agent(d["agent"]):
                collar.check_inbound(
                    hub, None if by in (None, "owner") else by, d["agent"],
                    is_owner=(by in (None, "owner")), text=reason or "",
                )
            why = (reason or "").strip() or f"cancelled by {by}"
            cur = hub.s.x(
                "UPDATE decisions SET state='cancelled', answer=?, answered_at=?, answered_by=? WHERE id=? AND state='open'",
                (why, now(), by, did),
            )
            if cur.rowcount == 1:
                hub.ack(where="idem=?", args=(f"decision:{did}",), actor="system")
                if d.get("agent") and hub.s.agent(d["agent"]):
                    hub.s.event(d["agent"], "system", f"decision {did} cancelled by {by}")
                woke = True
            cur_d = hub.s.decision(did)
    if woke:
        _wake(hub)
    return {"kind": "decision", "id": did, "state": cur_d["state"], "answer": cur_d.get("answer"),
            "answered_by": cur_d.get("answered_by")}


def wait_decision(hub, did, timeout=20.0):
    """Long-poll one decision until it leaves 'open' or the bounded wait chunk elapses. Returns decision_outcome()."""
    if not hub.s.decision(did):
        raise LookupError(did)
    wait_s = max(0.0, min(float(timeout), MAX_WAIT_CHUNK_S))
    deadline = time.time() + wait_s
    cond = getattr(hub, "_decision_cond", None)
    while True:
        gen = getattr(hub, "_decision_gen", 0)
        expire_blocking(hub)
        d = hub.s.decision(did)
        if not d:
            raise LookupError(did)
        if d["state"] != "open":
            return decision_outcome(d)
        now_s = time.time()
        exp = epoch(d.get("expires_at")) if d.get("expires_at") else 0.0
        if exp and exp <= now_s:
            continue  # expire_blocking on next iteration will close it atomically
        rem = deadline - now_s
        if exp:
            rem = min(rem, exp - now_s)
        if rem <= 0:
            if exp and exp <= time.time() + 0.005:
                time.sleep(max(0.0, exp - time.time()))
                continue
            return decision_outcome(d)
        if cond is not None:
            with cond:
                if getattr(hub, "_decision_gen", 0) != gen:
                    continue
                cond.wait(timeout=min(rem, 1.0) if not exp else rem)
        else:
            time.sleep(min(rem, 0.05))


def expire(hub, now_s=None):
    """Auto-ack stale hub/system inbox notices so resolved prompts, delivered holds, reset quotas, gone agents,
    and 24h+ transient notices clear on their own. Open decisions stay until answered/ignored unless the agent is gone.
    Returns the number of items cleared."""
    now_s = time.time() if now_s is None else now_s
    agents = {a["id"]: a for a in hub.s.agents(include_gone=True)}
    cleared = expire_blocking(hub, now_s=now_s)
    # 1. Open decisions whose asking agent is gone (F10c: atomic open-state conditional transition)
    for d in hub.s.decisions(open_only=True):
        a = agents.get(d.get("agent"))
        if a and a.get("gone"):
            woke = False
            with collar._COLLAR_LOCK:
                with hub.s.tx():
                    cur = hub.s.x(
                        "UPDATE decisions SET state='dismissed', answer='expired: agent gone', "
                        "answered_at=?, answered_by='expired' WHERE id=? AND state='open'",
                        (now(), d["id"]),
                    )
                    if cur.rowcount == 1:
                        hub.ack(where="idem=?", args=(f"decision:{d['id']}",), actor="system")
                        woke = True
                        cleared += 1
            if woke:
                _wake(hub)
    # 2. Open need notifications (excluding decision echoes, which follow their decision row)
    from . import antigravity, discovery
    agy_accts = {a["name"]: a for a in discovery.accounts() if a["kind"] == "antigravity"}
    rows = hub.s.q("SELECT * FROM notifications WHERE acked_at IS NULL AND level='need'")
    for r in rows:
        idem = r["idem"] or ""
        if idem.startswith("decision:"):
            continue
        kind = r["kind"] or "notify"
        aid = r["agent"]
        created = epoch(r["created_at"]) or 0
        age = max(0.0, now_s - created) if created else 0.0
        a = agents.get(aid) if aid and aid != "owner" else None
        drop = False
        if a and a.get("gone"):
            drop = True
        elif kind == "waiting":
            if not a or age >= NEED_TTL_S:
                drop = True
            elif age >= WAITING_GRACE_S:
                t = hub.t.term(aid) if hub.t.running(aid) else None
                try:
                    still = bool(t and t.dialog())
                except (OSError, ValueError):
                    still = False
                if not still:
                    drop = True
        elif kind == "stuck":
            if idem.startswith("held-120:"):
                parts = idem.split(":", 2)
                mid = parts[2] if len(parts) == 3 else None
                m = hub.s.message(mid) if mid else None
                if not m or m.get("state") != "queued":
                    drop = True
                elif a:
                    t = hub.t.term(aid) if hub.t.running(aid) else None
                    try:
                        still_blocked = bool(t and (t.dialog() or t.view()[2]))
                    except (OSError, ValueError):
                        still_blocked = False
                    if not still_blocked and age >= WAITING_GRACE_S:
                        drop = True
            elif a and a.get("last_reply_at") and created and (epoch(a["last_reply_at"]) or 0) > created:
                drop = True
            elif age >= NEED_TTL_S:
                drop = True
        elif kind == "quota":
            acct = agy_accts.get(r["source"] or "")
            if not acct or age >= NEED_TTL_S:
                drop = True
            else:
                hit = antigravity.quota_hit(acct.get("config_dir"), now=now_s)
                if not hit or hit["resets"] <= now_s or (created and hit["at"] > created + 60):
                    drop = True
                else:
                    subs, sub_at = antigravity.subscription_usage(acct.get("config_dir"), now=now_s)
                    own = [l for l in (subs or []) if "gemini" in l["group"].lower()]
                    if own and sub_at and created and sub_at > created and all(l["left"] > 0 for l in own):
                        drop = True
        elif age >= NEED_TTL_S:
            drop = True
        if drop:
            hub.ack(r["id"])
            cleared += 1
    return cleared


def lead_target(hub, agent_id, project=None):
    """The project lead who should triage a non-lead worker's `sb ask`/`sb notify` before the owner, or None
    when the caller is already the lead, is not an agent (owner/script), or no live unpaused lead exists."""
    if not agent_id or agent_id == "owner":
        return None
    sender = hub.s.agent(agent_id)
    if not sender or sender.get("gone"):
        return None
    pid = project or sender.get("project")
    if not pid or pid == "unsorted":
        return None
    proj = hub.s.project(pid)
    if not proj or proj.get("paused"):
        return None
    lead = hub.lead_of(pid, proj=proj)
    if not lead or lead == sender["id"]:
        return None
    la = hub.s.agent(lead)
    if not la or la.get("gone") or la.get("paused"):
        return None
    if hasattr(hub, "agent_exhausted") and hub.agent_exhausted(la):
        return None
    return lead


def route_ask(hub, agent_id, question, options=(), project=None):
    """Route a non-lead worker's `sb ask` to its project lead instead of the owner's inbox; None if it stays for owner."""
    lead = lead_target(hub, agent_id, project)
    if not lead:
        return None
    from . import nodes
    pid = project or hub.s.agent(agent_id)["project"]
    opts = " / ".join(options or [])
    body = (f"[Switchboard: {agent_id} ran `sb ask` on project {pid}. You hold its Lead seat: solve this yourself "
            f"and reply with `sb send {agent_id} \"...\"`. Escalate to the owner with `sb ask` only if it cannot "
            f"be solved or violates a rule.]\nQuestion: {question}" + (f"\nOptions: {opts}" if opts else ""))
    nodes.brief_if_new(hub, hub.s.agent(lead))
    m, _ = hub.s.enqueue(lead, body, frm=agent_id)
    hub.s.event(agent_id, "system", f"ask routed to project lead {lead}: {question[:140]}")
    return {"id": m["id"], "routed_to": lead, "project": pid, "agent": agent_id,
            "question": question, "options": list(options or []), "state": "routed"}


def route_notify(hub, agent_id, text, level="need", idem=None, project=None):
    """Route a non-lead worker's inbox-bound `sb notify` (level='need') to its project lead; None if it stays for owner."""
    if level == "info":
        return None
    text = (text or "").strip()
    if not text:
        raise ValueError("text is required")
    lead = lead_target(hub, agent_id, project)
    if not lead:
        return None
    from . import nodes
    pid = project or hub.s.agent(agent_id)["project"]
    body = (f"[Switchboard: {agent_id} ran `sb notify` on project {pid}. You hold its Lead seat: handle this "
            f"yourself (reply with `sb send {agent_id} \"...\"` if needed). Escalate to the owner with "
            f"`sb notify` or `sb ask` only if it cannot be solved or violates a rule.]\n{text}")
    nodes.brief_if_new(hub, hub.s.agent(lead))
    m, _ = hub.s.enqueue(lead, body, frm=agent_id, idem=f"lead-notify:{idem}" if idem else None)
    hub.s.event(agent_id, "system", f"notify routed to project lead {lead}: {text[:140]}")
    return {"id": m["id"], "routed_to": lead, "project": pid, "agent": agent_id,
            "text": text, "level": level, "state": "routed"}


def items(hub, project=None, *, viewer=None, viewer_verified=False):
    expire_blocking(hub)
    agents = {a["id"]: a for a in hub.s.agents(include_gone=True)}

    def proj_of(row):
        return row.get("project") or (agents.get(row.get("agent")) or {}).get("project") or "unsorted"

    out = []
    with collar._COLLAR_LOCK:
        for d in hub.s.decisions(open_only=True):
            p = proj_of(d)
            if project and p != project:
                continue
            red_d = bool(d.get("agent")) and collar.is_redacted(hub, d["agent"], viewer, verified=viewer_verified)
            item_d = {"kind": "decision", "id": d["id"], "project": p, "agent": d["agent"],
                      "text": collar.REDACTED_MARKER if red_d else d["question"],
                      "options": [] if red_d else d["options"], "created_at": d["created_at"],
                      "blocking": bool(d.get("blocking")), "pause_dispatch": bool(d.get("pause_dispatch")),
                      "expires_at": d.get("expires_at")}
            if red_d:
                item_d["redacted"] = True
            out.append(item_d)
        for n in hub.s.q("SELECT * FROM notifications WHERE acked_at IS NULL AND level='need' ORDER BY created_at DESC"):
            n = dict(n)
            if (n.get("idem") or "").startswith("decision:"):
                continue  # the decision itself is listed above
            p = proj_of(n)
            if project and p != project:
                continue
            red_n = bool(n.get("agent")) and collar.is_redacted(hub, n["agent"], viewer, verified=viewer_verified)
            item = {"kind": "need", "id": n["id"], "project": p, "agent": n["agent"],
                    "text": collar.REDACTED_MARKER if red_n else n["text"], "options": [],
                    "created_at": n["created_at"], "source": n.get("source")}
            if red_n:
                item["redacted"] = True
            elif n.get("kind") == "waiting":  # the hub noticed a dialog: offer its options right here
                col = collar.get_collar(hub, n["agent"])
                if col["mode"] not in collar.SEALED_MODES and not col["logic_only_lock"]:
                    ch = live_choices(hub, n["agent"])
                    if ch:
                        item.update(options=ch["options"], choices=True,
                                    text=f"{n['text']}\n{ch['question']}" if ch["question"] else n["text"])
            out.append(item)
    for x in out:
        t = epoch(x["created_at"])
        x["age_s"] = int(time.time() - t) if t else None
    out.sort(key=lambda x: x["created_at"] or "", reverse=True)
    by_project = {}
    for x in out:
        by_project[x["project"]] = by_project.get(x["project"], 0) + 1
    return {"project": project, "items": out, "count": len(out), "by_project": by_project}


def badge(hub):
    """For /api/overview: how many items wait, per project (cheap)."""
    expire_blocking(hub)
    counts = {}
    for d in hub.s.q("SELECT project, agent FROM decisions WHERE state='open'"):
        counts[d["project"] or "unsorted"] = counts.get(d["project"] or "unsorted", 0) + 1
    for n in hub.s.q("SELECT project, idem FROM notifications WHERE acked_at IS NULL AND level='need'"):
        if (n["idem"] or "").startswith("decision:"):
            continue
        counts[n["project"] or "unsorted"] = counts.get(n["project"] or "unsorted", 0) + 1
    return {"count": sum(counts.values()), "by_project": counts}


def live_choices(hub, aid):
    t = hub.t.term(aid) if aid else None
    try:
        return t.choices() if t else None
    except (OSError, ValueError):
        return None


def _pick(answer, options):
    """Which option the owner means: its label (case does not matter), its 1-based number, or a unique prefix."""
    a = (answer or "").strip().lower()
    for i, o in enumerate(options):
        if a == o.lower() or a == str(i + 1):
            return i
    hits = [i for i, o in enumerate(options) if o.lower().startswith(a)]
    return hits[0] if len(hits) == 1 else None


def done(hub, iid, answer=None, by="owner", quiet=False, cancel=False):
    """Cross one item off. A decision with an answer is answered; with cancel=True it is cancelled; without either it
    is dismissed/ignored. A terminal choice with an answer is made in the terminal. A need is acked, or replied to when
    an answer comes with it; the agent that filed it hears either (an ack only while it runs: nothing is started just to
    be told). quiet: the item just goes, the agent is told nothing (the owner lets it lie)."""
    collar.check_egress(hub, by, "inbox", byte_len=len(str(answer or "").encode("utf-8")))
    d = hub.s.decision(iid)
    if d:
        if d["state"] != "open":
            return {"kind": "decision", "id": iid, "state": d["state"], "answer": d.get("answer"),
                    "answered_by": d.get("answered_by")}
        if cancel:
            return cancel_decision(hub, iid, by=by)
        if answer:
            hub.answer(iid, answer, by=by)
            return {"kind": "decision", "id": iid, "state": "answered", "answer": answer, "answered_by": by}
        with collar._COLLAR_LOCK:
            collar.check_egress(hub, by, "inbox", byte_len=len(str(answer or "").encode("utf-8")))
            with hub.s.tx():
                d = hub.s.decision(iid)
                if not d or d["state"] != "open":
                    return {"kind": "decision", "id": iid, "state": d["state"] if d else "dismissed",
                            "answer": d.get("answer") if d else None, "answered_by": d.get("answered_by") if d else by}
                if (not quiet or d.get("blocking")) and d["agent"] and hub.s.agent(d["agent"]):
                    collar.check_inbound(
                        hub, None if by in (None, "owner") else by, d["agent"],
                        is_owner=(by in (None, "owner")), text=answer or d["question"],
                    )
                new_state = "ignored" if (d.get("blocking") and quiet) else "dismissed"
                hub.s.x("UPDATE decisions SET state=?, answer=?, answered_at=?, answered_by=? WHERE id=? AND state='open'",
                        (new_state, f"{'ignored' if quiet else 'dismissed'} by {by}", now(), by, iid))
                hub.ack(where="idem=?", args=(f"decision:{iid}",), actor="system")
                if d.get("blocking"):
                    if d["agent"] and hub.s.agent(d["agent"]):
                        hub.s.event(d["agent"], "system", f"human attestation {iid} {'ignored' if quiet else 'dismissed'} by {by}")
                    res = {"kind": "decision", "id": iid, "state": "ignored" if quiet else "dismissed", "answered_by": by}
                elif quiet:
                    res = {"kind": "decision", "id": iid, "state": "ignored", "answered_by": by}
                else:
                    if d["agent"] and hub.s.agent(d["agent"]):
                        hub.s.enqueue(d["agent"], f"Owner closed your question {iid} without answering it (\"{d['question'][:200]}\"): "
                                                  "treat it as no longer wanted; ask again only if it still matters.",
                                      frm="owner", idem=f"dismiss:{iid}")
                    res = {"kind": "decision", "id": iid, "state": "dismissed", "answered_by": by}
        _wake(hub)
        return res
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, by, "inbox", byte_len=len(str(answer or "").encode("utf-8")))
        n = hub.s.one("SELECT * FROM notifications WHERE id=?", (iid,))
        if not n:
            raise LookupError(iid)
        aid = n["agent"]
        if quiet:
            hub.ack(iid, actor=by)
            return {"kind": "need", "id": iid, "state": "ignored"}
        if answer and n["kind"] == "waiting":
            collar.check_lock_action(hub, aid, "choose")
            ch = live_choices(hub, aid)
            if not ch:
                raise ValueError("the terminal no longer shows that choice; open the agent to see where it is")
            k = _pick(answer, ch["options"])
            if k is None:
                raise ValueError("not one of its options: " + " / ".join(ch["options"]))
            if not hub.t.term(aid).choose(k):
                raise ValueError("the terminal's selection would not move; answer it in the terminal")
            hub.ack(iid, actor=by)
            hub.s.event(aid, "system", f"owner chose {ch['options'][k]!r} in the inbox: {ch['question'][:150]}")
            return {"kind": "need", "id": iid, "state": "answered", "answer": ch["options"][k]}
        with hub.s.tx():
            if n["kind"] == "notify" and aid and hub.s.agent(aid) and not hub.s.agent(aid)["gone"]:
                if answer or hub.t.running(aid) or aid in hub.t.switching:
                    collar.check_inbound(
                        hub, None if by in (None, "owner") else by, aid,
                        is_owner=(by in (None, "owner")), text=answer or n["text"] or "",
                    )
            hub.ack(iid, actor=by)
            if n["kind"] == "notify" and aid and hub.s.agent(aid) and not hub.s.agent(aid)["gone"]:
                notice = (n["text"] or "")[:300]
                if answer:
                    hub.s.enqueue(aid, f"Owner replied to your notice (\"{notice}\"): {answer}", frm=by, idem=f"reply:{iid}")
                    return {"kind": "need", "id": iid, "state": "answered", "answer": answer}
                if hub.t.running(aid) or aid in hub.t.switching:
                    hub.s.enqueue(aid, f"Owner acknowledged your notice (\"{notice}\"): seen, no answer given, nothing "
                                       "approved by it. Carry on; a decision you still need goes through sb ask.",
                                  frm=by, idem=f"ack:{iid}")
        return {"kind": "need", "id": iid, "state": "acked"}


def clear_notices(hub, project=None, *, by="owner"):
    """Quietly ack all open non-decision need notices (leaves open decisions untouched and wakes zero agents)."""
    agents = {a["id"]: a for a in hub.s.agents(include_gone=True)}
    rows = hub.s.q("SELECT id, project, agent, idem FROM notifications WHERE acked_at IS NULL AND level='need'")
    cleared = []
    for r in rows:
        if (r["idem"] or "").startswith("decision:"):
            continue
        p = r["project"] or (agents.get(r["agent"]) or {}).get("project") or "unsorted"
        if project and p != project:
            continue
        hub.ack(r["id"], actor=by)
        cleared.append(r["id"])
    return {"ok": True, "project": project, "cleared": len(cleared), "ids": cleared}
