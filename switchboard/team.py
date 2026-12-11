"""A project's team over a time window: who is on it, and the traffic between them (the Team view).

After dsh-context's Fleet tab (bowenliang123/dsh-context, Apache-2.0): agent cards, a cross-agent timeline with one
lane per agent and an arrow per message, and an event list. Sources here: the messages table (sb send, replies,
owner dispatches), shared notes, work items finished, and decisions filed for the owner.
"""
import time

from . import collar, fleet, nodes
from .store import iso_from_epoch

TRIM = 1200


def _cut(s):
    s = s or ""
    return s if len(s) <= TRIM else s[:TRIM] + "…"


def _msg_redacted(hub, m, viewer, viewer_verified):
    to_red = collar.is_redacted(hub, m["to_agent"], viewer, verified=viewer_verified)
    frm = m.get("from_agent")
    frm_red = (
        frm not in (None, "owner", "system")
        and collar.is_redacted(hub, frm, viewer, verified=viewer_verified)
        and not (viewer_verified and m["to_agent"] == viewer)
        and not collar.is_sterile_egress_text(m.get("body") or "")
    )
    brief_red = False
    if m.get("brief_meta"):
        bmeta, bvalid = nodes.parse_brief_meta(m)
        if not bvalid:
            brief_red = True
        elif bmeta and (
            collar.generation(hub) != bmeta.get("source_gen")
            or any(collar.is_redacted(hub, cid, viewer, verified=viewer_verified)
                   for cid in (bmeta.get("contributors") or ()))
        ):
            brief_red = True
    elif nodes.looks_like_legacy_brief(m) and (collar.generation(hub) > 0 or collar.has_any_active(hub)):
        brief_red = True
    return bool(to_red or frm_red or brief_red)


def view(hub, pid, hours=24.0, *, viewer=None, viewer_verified=False):
    s = hub.s
    hours = max(1.0, min(float(hours), 24 * 30))
    since = iso_from_epoch(time.time() - hours * 3600)
    mine = {a["id"]: a for a in s.q("SELECT * FROM agents WHERE project=?", (pid,))}
    live = {aid for aid, a in mine.items() if not a.get("gone")}
    ids = tuple(mine) or ("",)
    marks = ",".join("?" * len(ids))
    events = []
    with collar._COLLAR_LOCK:
        for m in s.q(f"SELECT * FROM messages WHERE created_at >= ? AND (to_agent IN ({marks}) OR from_agent IN ({marks})) "
                     "ORDER BY created_at", (since, *ids, *ids)):
            red = _msg_redacted(hub, m, viewer, viewer_verified)
            ev = {"kind": "reply" if m["is_reply"] else "message", "id": m["id"], "t": m["created_at"],
                  "from": m["from_agent"] or "owner", "to": m["to_agent"], "state": m["state"],
                  "delivered": m["delivered_at"], "done": m["finished_at"],
                  "body": collar.REDACTED_MARKER if red else _cut(m["body"]),
                  "reply": (collar.REDACTED_MARKER if (red and m.get("reply")) else _cut(m["reply"])),
                  "error": (collar.REDACTED_MARKER if (red and m.get("error")) else m["error"])}
            if red:
                ev["redacted"] = True
            events.append(ev)
        for n in s.q("SELECT * FROM notes WHERE project=? AND created_at >= ? ORDER BY id", (pid, since)):
            red = bool(n.get("agent") and collar.is_redacted(hub, n["agent"], viewer, verified=viewer_verified))
            ev = {"kind": "note", "id": f"n{n['id']}", "t": n["created_at"], "from": n["agent"] or "owner",
                  "body": collar.REDACTED_MARKER if red else _cut(n["text"])}
            if red:
                ev["redacted"] = True
            events.append(ev)
        for w in s.q("SELECT * FROM work WHERE project=? AND status='done' AND done_at >= ?", (pid, since)):
            prov = fleet._work_provenance_agents(hub, w)
            if w.get("agent") and w["agent"] not in ("owner", "system", "hub"):
                prov.add(w["agent"])
            red = any(collar.is_redacted(hub, aid, viewer, verified=viewer_verified) for aid in prov)
            ev = {"kind": "work", "id": f"w{w['id']}", "t": w["done_at"], "from": w["agent"] or "owner",
                  "body": f"#{w['id']} done: {collar.REDACTED_MARKER if red else w['title']}"}
            if red:
                ev["redacted"] = True
            events.append(ev)
        for d in s.q("SELECT * FROM decisions WHERE project=? AND created_at >= ?", (pid, since)):
            red = bool(d.get("agent") and collar.is_redacted(hub, d["agent"], viewer, verified=viewer_verified))
            ev = {"kind": "decision", "id": d["id"], "t": d["created_at"], "from": d["agent"] or "?", "to": "owner",
                  "state": d["state"], "done": d["answered_at"],
                  "body": collar.REDACTED_MARKER if red else _cut(d["question"]),
                  "reply": (collar.REDACTED_MARKER if (red and d.get("answer")) else _cut(d["answer"]))}
            if red:
                ev["redacted"] = True
            events.append(ev)
    events.sort(key=lambda e: e["t"] or "")
    seen = {e.get("from") for e in events} | {e.get("to") for e in events}
    agents = []
    for aid in sorted(set(live) | (seen - {None, "owner"})):
        a = mine.get(aid) or s.agent(aid) or {"id": aid}
        sent = sum(1 for e in events if e.get("from") == aid and e["kind"] in ("message", "reply"))
        got = sum(1 for e in events if e.get("to") == aid and e["kind"] in ("message", "reply"))
        agents.append({"id": aid, "title": a.get("title") or aid, "provider": a.get("provider"), "model": a.get("model"),
                       "state": a.get("state"), "gone": bool(a.get("gone")), "project": a.get("project"),
                       "outside": a.get("project") != pid, "context_tokens": a.get("context_tokens"),
                       "context_window": a.get("context_window"), "tokens_24h": a.get("tokens_24h"),
                       "last_activity": a.get("last_activity"), "sent": sent, "received": got})
    return {"project": pid, "hours": hours, "since": since, "now": iso_from_epoch(time.time()),
            "lead": hub.lead_of(pid), "agents": agents, "events": events}
