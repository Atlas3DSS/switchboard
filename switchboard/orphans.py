"""Anti-dual-amnesia orphan check & review-after clock (0 LLM tokens, deterministic, low-noise).

Prevents parked/paused queue items and open master-work items from silently disappearing after context compaction:
  - Optional `review_after` (e.g. `7d`, `14d`, `2w`, `YYYY-MM-DD`) on `sb work` and `sb queue` items.
  - Deterministic `scan()` finds expired `review_after` items, paused queue items untouched >7d (without a future
    review clock), and stale open `sb work` items untouched >14d (without a future review clock).
  - `tick()` surfaces at most ONE batched, non-spammy decision prompt (compatible with the dashboard ask-modal's
    1-click A/B/C options: Re-park +14d / Resume due paused / Close stale) and `handle_answer()` applies the choice.
"""
from datetime import datetime, timezone
import json
import re
import time

from . import queues
from .store import epoch, iso_from_epoch, new_id, now

DEFAULT_PAUSED_DAYS = 7
DEFAULT_STALE_WORK_DAYS = 14
PROMPT_COOLDOWN_S = 7 * 86400   # same set of due items is not re-prompted for 7 days
MIN_PROMPT_GAP_S = 24 * 3600    # at most one orphan review prompt per day even if new items expire
TICK_EVERY_S = 3600
OPT_REPARK = "Re-park +14d"
OPT_RESUME = "Resume due paused"
OPT_CLOSE = "Close stale"
ORPHAN_OPTIONS = [OPT_REPARK, OPT_RESUME, OPT_CLOSE]
_REL_RE = re.compile(r"^(\d+)\s*([hdw])$", re.I)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REPARK_RE = re.compile(r"re-?park\s*\+?\s*(\d+)\s*([hdw])", re.I)


def parse_review_after(val, now_s=None):
    """Parse `7d`, `14d`, `2w`, `48h`, `YYYY-MM-DD`, or ISO UTC timestamp into an ISO UTC string (or None to clear)."""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "off", "clear", "-"):
        return None
    base = time.time() if now_s is None else float(now_s)
    m = _REL_RE.match(s)
    if m:
        n = int(m.group(1))
        if n <= 0 or n > 3650:
            raise ValueError(f"review_after duration out of range: {val!r}")
        mult = {"h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2).lower()]
        return iso_from_epoch(base + n * mult)
    if _DATE_RE.match(s):
        try:
            datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as e:
            raise ValueError(f"invalid --review-after date {val!r}: {e}") from e
        return s + "T00:00:00Z"
    ts = epoch(s)
    if ts > 0:
        return iso_from_epoch(ts)
    raise ValueError(f"invalid --review-after {val!r} (use e.g. 7d, 14d, 2w, 48h, YYYY-MM-DD, or clear)")


def _clip(text, n=120):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n] + "…"


def scan(hub, project=None, now_s=None, paused_days=DEFAULT_PAUSED_DAYS, stale_work_days=DEFAULT_STALE_WORK_DAYS):
    """Deterministically list expired review-after items, paused queue items >paused_days, and stale work >stale_work_days."""
    now_s = time.time() if now_s is None else float(now_s)
    queues.init(hub.s)
    items = []

    # 1. Master work items (open only: todo / doing / blocked)
    w_sql = "SELECT * FROM work WHERE status IN ('todo','doing','blocked')"
    w_args = []
    if project:
        w_sql += " AND project=?"
        w_args.append(project)
    for r in hub.s.q(w_sql + " ORDER BY id ASC", tuple(w_args)):
        rev = r.get("review_after")
        rev_t = epoch(rev) if rev else 0.0
        upd_t = epoch(r.get("updated_at") or r.get("created_at"))
        age_d = max(0, int((now_s - upd_t) // 86400)) if upd_t else 0
        if rev_t and rev_t <= now_s:
            items.append({
                "bucket": "expired_review", "source": "work", "id": r["id"], "project": r.get("project") or "unsorted",
                "title": r["title"], "state": r["status"], "priority": r.get("priority"), "agent": r.get("agent"),
                "age_days": age_d, "review_after": rev,
                "reason": f"review-after expired ({rev[:10]})",
            })
        elif rev_t and rev_t > now_s:
            continue  # explicitly parked with a future review clock
        elif upd_t and (now_s - upd_t) >= stale_work_days * 86400:
            items.append({
                "bucket": "stale_work", "source": "work", "id": r["id"], "project": r.get("project") or "unsorted",
                "title": r["title"], "state": r["status"], "priority": r.get("priority"), "agent": r.get("agent"),
                "age_days": age_d, "review_after": None,
                "reason": f"open {r['status']} untouched {age_d}d (>={stale_work_days}d)",
            })

    # 2. Canonical project queue items (active states; paused >paused_days or expired review_after)
    q_sql = "SELECT * FROM project_queue WHERE state IN ('queued','claimed','running','paused')"
    q_args = []
    if project:
        q_sql += " AND project=?"
        q_args.append(project)
    for r in hub.s.q(q_sql + " ORDER BY project ASC, id ASC", tuple(q_args)):
        rev = r.get("review_after")
        rev_t = epoch(rev) if rev else 0.0
        upd_t = epoch(r.get("updated_at") or r.get("created_at"))
        age_d = max(0, int((now_s - upd_t) // 86400)) if upd_t else 0
        if rev_t and rev_t <= now_s:
            items.append({
                "bucket": "expired_review", "source": "queue", "id": r["id"], "project": r["project"],
                "title": r["title"], "state": r["state"], "priority": r.get("priority"), "pool": r.get("pool"),
                "age_days": age_d, "review_after": rev,
                "reason": f"review-after expired ({rev[:10]})",
            })
        elif rev_t and rev_t > now_s:
            continue
        elif r["state"] == "paused" and upd_t and (now_s - upd_t) >= paused_days * 86400:
            items.append({
                "bucket": "stale_paused_queue", "source": "queue", "id": r["id"], "project": r["project"],
                "title": r["title"], "state": r["state"], "priority": r.get("priority"), "pool": r.get("pool"),
                "age_days": age_d, "review_after": None,
                "reason": f"paused untouched {age_d}d (>={paused_days}d)",
            })

    order = {"expired_review": 0, "stale_paused_queue": 1, "stale_work": 2}
    items.sort(key=lambda x: (order.get(x["bucket"], 9), -x["age_days"], x["project"], x["id"]))
    counts = {
        "total": len(items),
        "expired_review": sum(1 for x in items if x["bucket"] == "expired_review"),
        "stale_paused_queue": sum(1 for x in items if x["bucket"] == "stale_paused_queue"),
        "stale_work": sum(1 for x in items if x["bucket"] == "stale_work"),
    }
    return {
        "ts": iso_from_epoch(now_s),
        "project": project,
        "thresholds": {"paused_days": paused_days, "stale_work_days": stale_work_days},
        "counts": counts,
        "items": items,
        "text": format_report(items, counts),
    }


def format_report(items, counts, limit=None):
    """Compact human-readable orphan digest."""
    if not items:
        return "No orphaned or review-due items."
    c = counts
    head = (f"Orphan check: {c['total']} item(s) due "
            f"({c['expired_review']} expired review, {c['stale_paused_queue']} paused queue >7d, "
            f"{c['stale_work']} stale work >14d)")
    shown = items[:limit] if limit else items
    lines = [head]
    for it in shown:
        ref = f"work #{it['id']}" if it["source"] == "work" else f"queue {it['project']}/#{it['id']}"
        proj = f" ({it['project']})" if it["source"] == "work" and it["project"] != "unsorted" else ""
        lines.append(f"  - {ref}{proj} [{it['state']}, {it['age_days']}d]: {_clip(it['title'], 95)} — {it['reason']}")
    if limit and len(items) > limit:
        lines.append(f"  ... +{len(items) - limit} more (run `sb orphans` for full list)")
    return "\n".join(lines)


def _fingerprint(items):
    return sorted(f"{it['source']}:{it['project']}:{it['id']}:{it['bucket']}" for it in items)


def prompt_if_due(hub, now_s=None, force=False, project=None):
    """Surface at most ONE batched, non-spammy ask-modal decision when orphan/review-due items exist."""
    now_s = time.time() if now_s is None else float(now_s)
    res = scan(hub, project=project, now_s=now_s)
    items = res["items"]
    if not items:
        return {"prompted": False, "reason": "no_orphans", "counts": res["counts"]}
    # Never stack a second open orphan review prompt while one is already waiting for the owner.
    for d in hub.s.decisions(open_only=True):
        if (d.get("question") or "").startswith("[Orphan review]"):
            return {"prompted": False, "reason": "already_open", "decision_id": d["id"], "counts": res["counts"]}
    fp = _fingerprint(items)
    state = hub.s.setting("orphans_prompt", {}) or {}
    if not force:
        last_at = float(state.get("at") or 0)
        if state.get("fingerprint") == fp and now_s - last_at < PROMPT_COOLDOWN_S:
            return {"prompted": False, "reason": "cooldown_same_items", "counts": res["counts"]}
        if now_s - last_at < MIN_PROMPT_GAP_S:
            return {"prompted": False, "reason": "daily_rate_limit", "counts": res["counts"]}
    question = "[Orphan review] " + format_report(items, res["counts"], limit=10)
    proj = project or "switchboard"
    did = new_id("d")
    hub.s.x("INSERT INTO decisions(id,project,agent,question,options,created_at) VALUES(?,?,?,?,?,?)",
            (did, proj, "switchboard", question, json.dumps(ORPHAN_OPTIONS), now()))
    opts = " / ".join(ORPHAN_OPTIONS)
    hub.notify("switchboard", f"asks: {question} ({opts})", kind="decision", idem=f"decision:{did}", project=proj)
    refs = [{"source": it["source"], "project": it["project"], "id": it["id"], "state": it["state"]} for it in items]
    hub.s.set_setting(f"orphan_dec:{did}", refs)
    hub.s.set_setting("orphans_prompt", {"at": now_s, "decision_id": did, "fingerprint": fp})
    return {"prompted": True, "decision_id": did, "counts": res["counts"]}


def handle_answer(hub, did, answer):
    """Apply the owner's 1-click answer on an `[Orphan review]` decision deterministically. Returns summary or None."""
    key = f"orphan_dec:{did}"
    refs = hub.s.setting(key)
    if not refs:
        return None
    hub.s.set_setting(key, None)
    ans = (answer or "").strip()
    low = ans.lower()
    acted = {"reparked": 0, "resumed": 0, "closed": 0}
    m_repark = _REPARK_RE.search(ans)
    if low == OPT_REPARK.lower() or m_repark:
        dur = f"{m_repark.group(1)}{m_repark.group(2).lower()}" if m_repark else "14d"
        rev_iso = parse_review_after(dur)
        ts = now()
        for r in refs:
            if r["source"] == "work":
                hub.s.x("UPDATE work SET review_after=?, updated_at=? WHERE id=? AND status IN ('todo','doing','blocked')",
                        (rev_iso, ts, int(r["id"])))
                acted["reparked"] += 1
            elif r["source"] == "queue":
                try:
                    queues.update_item(hub.s, r["project"], int(r["id"]), {"review_after": rev_iso}, actor="owner")
                    acted["reparked"] += 1
                except LookupError:
                    pass
    elif low == OPT_RESUME.lower() or low.startswith("resume"):
        ts = now()
        for r in refs:
            if r["source"] == "queue" and r.get("state") == "paused":
                try:
                    queues.transition(hub.s, r["project"], int(r["id"]), "resume", {"note": "resumed via orphan review"}, actor="owner")
                    acted["resumed"] += 1
                except (LookupError, ValueError):
                    pass
            elif r["source"] == "work":
                hub.s.x("UPDATE work SET review_after=NULL, updated_at=? WHERE id=? AND status IN ('todo','doing','blocked')",
                        (ts, int(r["id"])))
                acted["resumed"] += 1
    elif low == OPT_CLOSE.lower() or low.startswith("close"):
        ts = now()
        for r in refs:
            if r["source"] == "work":
                hub.s.x("UPDATE work SET status='dropped', review_after=NULL, done_at=?, updated_at=? "
                        "WHERE id=? AND status IN ('todo','doing','blocked')", (ts, ts, int(r["id"])))
                acted["closed"] += 1
            elif r["source"] == "queue" and r.get("state") == "paused":
                try:
                    queues.transition(hub.s, r["project"], int(r["id"]), "cancel", {"note": "closed via orphan review"}, actor="owner")
                    acted["closed"] += 1
                except (LookupError, ValueError):
                    pass
    return acted


def tick(hub):
    """Hourly zero-token orphan check; prompts at most once per day / 7d per identical set."""
    return prompt_if_due(hub)
