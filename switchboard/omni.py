"""Unified Atlas Omni / Prompt Mode engine & native atlas-ingine turn orchestrator.

Powers both:
1. Global Switchboard Prompt Mode (Ctrl+F10 <-> Power User Mode, aligned with atlas_ui_schema.json
   switchboard_front_end + omni_front_end): one Omni Input bar, inline multimodal canvas, monotonic
   Verified Ledger, single oldest `needs_you` line, and silent routing to local ingine-serve or
   Switchboard project leads when ingine-serve is offline.
2. Per-agent native multimodal panes for `provider='atlas-ingine'` inside Power User Mode (zero PTY/xterm).
"""
import base64
import json
import os
import queue
import re
import shutil
import threading
import time

from . import branches, claims, discovery, hosts, inbox, ingine, ledger, shared, transcript
from .store import epoch, new_id, now, upload_path

GLOBAL_SCOPE = "omni"
MAX_HISTORY_TURNS = 24
MEDIA_REQUEST_RE = re.compile(
    r"\b(generate|create|draw|render|make|compose|film|speak|say aloud|voiceover|tts|video|clip|animation|"
    r"music|song|track|soundtrack|3d model|mesh|stl|glb|picture|image|illustration|poster)\b",
    re.I,
)
TARGET_RE = re.compile(r"^(?:@([\w.-]+)|([\w.-]+):)\s+(.+)$", re.S)

_installed_cache = None


def installed_apps():
    """Detect installed Atlas Creative Suite sibling apps once for conditional handoff pills."""
    global _installed_cache
    if _installed_cache is not None:
        return dict(_installed_cache)
    ws_root = os.path.expanduser(os.environ.get("SB_WORKSPACE", "~/workspace"))
    out = {
        "blender": bool(shutil.which("blender") or os.path.exists(os.path.join(ws_root, "blender"))),
        "godot": bool(shutil.which("godot") or shutil.which("godot4")),
        "dragonfruit": bool(shutil.which("dragonfruit")),
    }
    _installed_cache = out
    return dict(out)


def _scope_session_id(hub, scope):
    if scope == GLOBAL_SCOPE:
        sid = hub.s.setting("omni_session_id")
        if not sid:
            sid = new_id("omni")
            hub.s.set_setting("omni_session_id", sid)
        return sid
    a = hub.s.agent(scope)
    if not a:
        raise LookupError(f"unknown agent {scope}")
    sid = a.get("session_id")
    if not sid:
        sid = new_id("ing")
        hub.s.set_agent(scope, session_id=sid)
    return sid


def _ledger_path(scope):
    return ledger.ledger_path(scope or GLOBAL_SCOPE)


def read_ledger(scope=GLOBAL_SCOPE, limit=80):
    return ledger.read_entries(scope or GLOBAL_SCOPE, limit=limit)


def append_ledger(scope, label, item_id, item_type="text", agent=None, channel="text",
                  verification="unverified", metrics=None, restored_from=None,
                  entry_type="checkpoint", key=None, data=None, receipt_id=None):
    """Monotonic SHA-256 hash-chained append-only Verified Ledger entry (never deletes)."""
    return ledger.append_entry(
        scope or GLOBAL_SCOPE,
        entry_type,
        key or item_id or label or "checkpoint",
        data if data is not None else {"label": (label or "checkpoint")[:140]},
        label=(label or "checkpoint")[:140],
        actor=agent or "host",
        verification=verification,
        receipt_id=receipt_id,
        item_id=item_id,
        item_type=item_type,
        channel=channel,
        restored_from=restored_from,
        metrics=metrics,
    )


def render_verified_state(scope=GLOBAL_SCOPE, max_tokens=1000, query=""):
    """Deterministic compact Verified Ledger state renderer for prompt injection."""
    return ledger.render_verified_state(scope or GLOBAL_SCOPE, max_tokens=max_tokens, query=query)


def _extract_code_or_text_items(text):
    """Split a reply containing fenced code blocks into clean text + code canvas items."""
    text = (text or "").strip()
    if not text:
        return []
    parts = re.split(r"```([a-zA-Z0-9_+-]*)\n(.*?)```", text, flags=re.S)
    if len(parts) == 1:
        return [{"type": "text", "text": text}]
    items = []
    i = 0
    while i < len(parts):
        prose = parts[i].strip()
        if prose:
            items.append({"type": "text", "text": prose})
        if i + 2 < len(parts):
            lang = parts[i + 1].strip() or "text"
            code = parts[i + 2].rstrip()
            if code:
                items.append({"type": "code", "language": lang, "text": code})
        i += 3
    return items or [{"type": "text", "text": text}]


def _normalize_media_item(raw, project, agent):
    """Persist any inline base64 media item into Switchboard's state media store and return a canvas item."""
    itype = raw.get("type") or "image"
    if raw.get("media_id") and raw.get("url"):
        return dict(raw)
    b64 = raw.get("b64") or raw.get("data_b64") or raw.get("data")
    mtype = raw.get("media_type") or {
        "image": "image/png", "video": "video/mp4", "voice": "audio/wav",
        "music": "audio/mpeg", "model_3d": "model/gltf-binary",
    }.get(itype, "application/octet-stream")
    if isinstance(b64, str) and b64:
        if b64.startswith("data:") and "," in b64:
            head, b64 = b64.split(",", 1)
            m = re.match(r"data:([^;]+);base64", head)
            if m:
                mtype = m.group(1)
        try:
            blob = base64.b64decode(b64)
            meta = ingine.save_media(blob, mtype, project=project, agent=agent, name=raw.get("name"))
            return {
                "type": itype,
                "media_id": meta["id"],
                "url": meta["url"],
                "media_type": meta["media_type"],
                "bytes": meta["bytes"],
                "caption": raw.get("caption") or raw.get("text") or "",
                "duration_s": raw.get("duration_s"),
                "name": meta["name"],
            }
        except Exception:
            pass
    return dict(raw)


_BLOCKED_NEED_RE = re.compile(
    r"\b(blocked|stuck|waiting|approval|approve|permission|confirm|failed|error|halt|stop|need your|needs you|decide|choice)\b",
    re.I,
)


def _needs_you(hub):
    """Oldest waiting decision or blocked-agent page for switchboard_front_end.needs_you (one at a time).
    For-information pages and progress reports stay in Power User Mode."""
    ib = inbox.items(hub)
    cand = [
        x for x in ib["items"]
        if x["kind"] == "decision"
        or (x["kind"] == "need" and x.get("agent") and (x.get("choices") or _BLOCKED_NEED_RE.search(x.get("text") or "")))
    ]
    if not cand:
        return None
    cand.sort(key=lambda x: x.get("created_at") or "")  # oldest first per schema
    top = cand[0]
    return {
        "id": top["id"],
        "kind": top["kind"],
        "project": top["project"],
        "agent": top.get("agent") or top.get("source") or "agent",
        "text": top["text"],
        "options": top.get("options") or [],
        "choices": bool(top.get("choices")),
        "created_at": top.get("created_at"),
        "waiting_count": len(cand),
    }


def _active_jobs(hub, limit=6):
    rows = hub.s.q("SELECT id, name, project, agent, host, state, started_at, created_at FROM jobs "
                   "WHERE state IN ('running','queued') AND adopted=0 ORDER BY COALESCE(started_at, created_at) DESC LIMIT ?",
                   (limit,))
    out = []
    now_s = time.time()
    for r in rows:
        t0 = epoch(r["started_at"] or r["created_at"])
        out.append({
            "id": r["id"], "name": r["name"], "project": r["project"], "agent": r["agent"],
            "host": r["host"], "state": r["state"], "elapsed_s": int(max(0, now_s - t0)) if t0 else 0,
        })
    return out


class OmniBus:
    """In-hub Prompt Mode & atlas-ingine turn runner with SSE broadcast and abortable streams."""

    def __init__(self, hub):
        self.hub = hub
        self.lock = threading.Lock()
        self.subs = {}  # scope -> set of Queue
        self.sub_projects = {}  # Queue -> project filter (or None)
        self.active = {}  # scope -> {"cancel": Event, "word": str, "started_at": float, "item_id": str}
        self.watches = {}  # msg_id -> {"scope": str, "agent": str, "item_id": str, "channel": str, "label": str}
        ingine.ingine_dir()
        ingine.media_root()

    def subscribe(self, scope=GLOBAL_SCOPE, project=None):
        q = queue.Queue(maxsize=256)
        with self.lock:
            self.subs.setdefault(scope, set()).add(q)
            self.sub_projects[q] = project or None
        return q

    def unsubscribe(self, scope, q):
        with self.lock:
            s = self.subs.get(scope)
            if s:
                s.discard(q)
            self.sub_projects.pop(q, None)

    def emit(self, scope, event, data, project=None):
        payload = {"event": event, "data": data, "ts": now()}
        with self.lock:
            raw_targets = list(self.subs.get(scope) or ())
            if project:
                targets = [q for q in raw_targets if self.sub_projects.get(q) in (None, project)]
            else:
                targets = raw_targets
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except (queue.Empty, queue.Full):
                    pass

    def status_of(self, scope=GLOBAL_SCOPE):
        with self.lock:
            act = self.active.get(scope)
        if act:
            return {"state": "working", "word": act["word"],
                    "elapsed_s": round(time.time() - act["started_at"], 1), "item_id": act["item_id"]}
        h = ingine.health(self.hub.s)
        return {"state": "ready" if h["ok"] else "offline", "word": "ready" if h["ok"] else "not connected",
                "elapsed_s": 0, "item_id": None}

    def state(self, scope=GLOBAL_SCOPE, limit=60, project=None):
        sid = _scope_session_id(self.hub, scope)
        path = ingine.path_for(sid)
        chat = ingine.read_chat(path, limit=limit) if path else {"entries": [], "before": None, "latest": None}
        h = ingine.health(self.hub.s)
        st = self.status_of(scope)
        halt = self.hub.s.setting("halt") or None
        # Merge host control plane ledger state (preferring active project scope when it has verified entries).
        # Verify every scope that contributes entries to the strip so a broken chain in either scope is flagged.
        ledger_scope = scope
        if project and project != scope and ledger.read_entries(project, limit=1):
            ledger_scope = project
        entries = ledger.read_entries(ledger_scope, limit=80)
        chain = ledger.verify_chain(ledger_scope)
        if ledger_scope != scope:
            own = ledger.read_entries(scope, limit=40)
            if own:
                entries = sorted(entries + own, key=lambda r: r.get("created_at") or "")[-80:]
                own_chain = ledger.verify_chain(scope)
                chain = {
                    "ok": bool(chain["ok"] and own_chain["ok"]),
                    "count": int(chain["count"]) + int(own_chain["count"]),
                    "head_seq": chain["head_seq"],
                    "head_hash": chain["head_hash"],
                    "errors": list(chain.get("errors") or []) + list(own_chain.get("errors") or []),
                }
        mstate = ledger.materialized_state(ledger_scope)
        branch_scope = project if (project and project != GLOBAL_SCOPE) else None
        recent_branches = branches.list_searches(limit=6, scope=branch_scope)
        return {
            "scope": scope,
            "session_id": sid,
            "entries": chat["entries"],
            "ledger": entries,
            "ledger_scope": ledger_scope,
            "ledger_chain": {
                "ok": chain["ok"],
                "count": chain["count"],
                "head_seq": chain["head_seq"],
                "head_hash": chain["head_hash"],
            },
            "ledger_counts": {k: len(mstate[k]) for k in ("facts", "constraints", "artifacts", "verdicts",
                                                          "blockers", "winners", "repairs", "observations")},
            "branches": recent_branches,
            "engine": h,
            "status": st,
            "needs_you": _needs_you(self.hub) if scope == GLOBAL_SCOPE else None,
            "halt": halt if (scope == GLOBAL_SCOPE and halt and halt.get("active")) else None,
            "jobs": _active_jobs(self.hub) if scope == GLOBAL_SCOPE else [],
            "installed_apps": installed_apps(),
        }

    def emit_ledger_update(self, scope, entry=None):
        """Broadcast Verified Ledger chain head + new entry to matching scope/project subscribers only."""
        chain = ledger.verify_chain(scope)
        mstate = ledger.materialized_state(scope)
        payload = {
            "scope": scope,
            "entry": entry,
            "chain": {
                "ok": chain["ok"],
                "count": chain["count"],
                "head_seq": chain["head_seq"],
                "head_hash": chain["head_hash"],
            },
            "counts": {k: len(mstate[k]) for k in ("facts", "constraints", "artifacts", "verdicts",
                                                   "blockers", "winners", "repairs", "observations")},
            "entries": ledger.read_entries(scope, limit=40),
        }
        self.emit(scope, "ledger", payload)
        if scope != GLOBAL_SCOPE:
            self.emit(GLOBAL_SCOPE, "ledger", payload, project=scope)

    def emit_branch_update(self, scope, info):
        """Broadcast live fractal 5->3->2->1 branch progress or completion to matching scope/project subscribers."""
        self.emit(scope, "branch", info)
        if scope != GLOBAL_SCOPE:
            self.emit(GLOBAL_SCOPE, "branch", info, project=scope)

    def cancel(self, scope=GLOBAL_SCOPE):
        with self.lock:
            act = self.active.get(scope)
        if not act:
            return {"cancelled": False}
        act["cancel"].set()
        return {"cancelled": True, "item_id": act["item_id"]}

    def _resolve_target(self, text):
        """If prompt explicitly starts with '@agent ...' or 'project: ...', return (target_id, stripped_text)."""
        m = TARGET_RE.match(text or "")
        if not m:
            return None, text
        cand = (m.group(1) or m.group(2) or "").strip()
        rest = (m.group(3) or "").strip()
        if not cand or not rest:
            return None, text
        ag = self.hub.s.agent(cand)
        if ag and not ag.get("gone") and ag["provider"] != "shell":
            return ag["id"], rest
        proj = self.hub.s.project(cand)
        if proj:
            lead = self.hub.lead_of(proj["id"])
            if lead:
                return lead, rest
        return None, text

    def _attachment_metas(self, attachment_ids):
        out = []
        for uid in attachment_ids or ():
            p, mt = upload_path(uid)
            if p:
                out.append({"id": uid, "url": f"/api/uploads/{uid}", "path": p, "media_type": mt})
                continue
            mm = ingine.media_meta(uid)
            if mm:
                out.append({"id": mm["id"], "url": mm["url"], "path": mm["path"],
                            "media_type": mm["media_type"], "name": mm.get("name")})
        return out

    def _build_messages(self, scope, sid, prompt_text, attachments, system_note=None):
        msgs = []
        verified_ctx = ledger.render_verified_state(scope, max_tokens=800, query=prompt_text or "")
        sys_parts = [p for p in (system_note, verified_ctx) if p]
        if sys_parts:
            msgs.append({"role": "system", "content": "\n\n".join(sys_parts)})
        path = ingine.path_for(sid)
        if path:
            hist = ingine.read_chat(path, limit=MAX_HISTORY_TURNS)["entries"]
            for e in hist:
                if e["role"] in ("user", "assistant") and e.get("text"):
                    msgs.append({"role": e["role"], "content": e["text"]})
        img_parts = []
        other_refs = []
        for a in attachments:
            if str(a.get("media_type") or "").startswith("image/") and len(img_parts) < ingine.MAX_CHAT_IMAGES:
                try:
                    img_parts.append({"type": "image_url", "image_url": {"url": ingine.encode_image_data_url(a["path"], a["media_type"])}})
                except OSError:
                    other_refs.append(a["path"])
            else:
                other_refs.append(a.get("path") or a.get("url") or a.get("id"))
        full_prompt = prompt_text
        if other_refs:
            full_prompt = (full_prompt + "\n\n[Attached references: " + ", ".join(other_refs) + "]").strip()
        if img_parts:
            content = ([{"type": "text", "text": full_prompt}] if full_prompt else []) + img_parts
            msgs.append({"role": "user", "content": content})
        else:
            msgs.append({"role": "user", "content": full_prompt})
        return msgs

    def _route_to_switchboard_agent(self, scope, sid, target_aid, text, channel, attachments, label):
        """Send prompt silently to a Switchboard agent/lead and watch for its reply to mirror onto the canvas."""
        upload_ids = [a["id"] for a in attachments if a["id"].startswith("u-")]
        extra_refs = [a["path"] for a in attachments if not a["id"].startswith("u-") and a.get("path")]
        body = text + ("\n\n[Attached files: " + ", ".join(extra_refs) + "]" if extra_refs else "")
        res = self.hub.send({"to": target_aid, "body": body, "from": "owner", "attachments": upload_ids})
        mid = res["message"]["id"]
        item_id = new_id("it")
        with self.lock:
            self.watches[mid] = {
                "scope": scope, "sid": sid, "agent": target_aid, "item_id": item_id,
                "channel": channel, "label": label[:120], "started_at": time.time(),
                "last_stream_text": "", "last_state": "queued",
                "baseline_text": ((self.hub.s.agent(target_aid) or {}).get("last_text") or "").strip(),
            }
        ag = self.hub.s.agent(target_aid) or {}
        prov = ag.get("provider") or "agent"
        self.emit(scope, "status", {"state": "working", "word": f"{target_aid} ({prov})", "agent": target_aid,
                                    "provider": prov, "item_id": item_id})
        return {"ok": True, "routed_to": target_aid, "message_id": mid, "item_id": item_id, "scope": scope}

    def poll_watches(self):
        """Check replies to prompts routed to Switchboard project leads and deliver queued sb-send messages
        addressed to native atlas-ingine agents."""
        # 1. Deliver queued messages addressed to mode='omni' (atlas-ingine) agents
        for a in self.hub.s.agents():
            if a.get("mode") != "omni" or a.get("paused"):
                continue
            aid = a["id"]
            with self.lock:
                busy = aid in self.active
            if busy:
                continue
            m = self.hub.s.one("SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at LIMIT 1", (aid,))
            if not m:
                continue
            self.hub.s.x("UPDATE messages SET state='delivering', delivered_at=?, attempts=attempts+1 WHERE id=? AND state='queued'",
                         (now(), m["id"]))
            try:
                atts = json.loads(m.get("attachments") or "[]")
            except ValueError:
                atts = []
            body = m["body"] or ""
            if m.get("from_agent") and m["from_agent"] != "owner":
                body = f"[from {m['from_agent']} via sb] {body}"
            res = self.submit({"agent": aid, "text": body, "channel": "agent", "attachments": atts})
            if not res.get("ok"):
                self.hub.s.x("UPDATE messages SET state='failed', error=?, finished_at=? WHERE id=?",
                             (res.get("error") or "atlas-ingine offline", now(), m["id"]))
            else:
                self.hub.s.x("UPDATE messages SET state='done', finished_at=? WHERE id=?", (now(), m["id"]))

        # 2. Stream live progress and mirror replies from API/CLI Switchboard agents back onto Prompt Mode canvas
        with self.lock:
            items = list(self.watches.items())
        if not items:
            return
        for mid, w in items:
            m = self.hub.s.message(mid)
            if not m:
                with self.lock:
                    self.watches.pop(mid, None)
                continue
            ag = self.hub.s.agent(w["agent"]) or {}
            prov = ag.get("provider") or "agent"
            if m["state"] in ("queued", "delivering", "delivered"):
                # Live incremental streaming for API agents (Claude, Codex, Antigravity/Gemini, built-in API)
                live_text = ""
                if m["state"] == "delivered":
                    try:
                        p = discovery.transcript_path(prov, ag.get("session_id"), ag.get("account"))
                        if p and os.path.exists(p):
                            t_txt, t_ts = transcript.last_reply(p, prov)
                            if t_txt and (not t_ts or epoch(t_ts) >= w["started_at"] - 2):
                                live_text = t_txt.strip()
                    except Exception:
                        live_text = ""
                    if not live_text:
                        cand = (ag.get("last_text") or "").strip()
                        if cand and cand != w.get("baseline_text"):
                            live_text = cand
                prev = w.get("last_stream_text") or ""
                if live_text and live_text != prev:
                    chunk = live_text[len(prev):] if live_text.startswith(prev) else live_text
                    if chunk:
                        w["last_stream_text"] = live_text
                        self.emit(w["scope"], "delta", {
                            "item_id": w["item_id"],
                            "agent": w["agent"],
                            "provider": prov,
                            "text": chunk,
                            "replace": not live_text.startswith(prev),
                        })
                if m["state"] != w.get("last_state"):
                    w["last_state"] = m["state"]
                    word = {"queued": f"queued · {w['agent']}", "delivering": f"delivering · {w['agent']}",
                            "delivered": f"writing · {w['agent']}"}[m["state"]]
                    self.emit(w["scope"], "status", {
                        "state": "working", "word": word, "agent": w["agent"], "provider": prov,
                        "elapsed_s": round(time.time() - w["started_at"], 1), "item_id": w["item_id"],
                    })
                continue
            if m["state"] in ("done", "failed", "interrupted"):
                with self.lock:
                    self.watches.pop(mid, None)
                reply = (m.get("reply") or "").strip()
                if not reply and m["state"] == "done":
                    reply = (ag.get("last_text") or "").strip()
                if not reply and m["state"] != "done":
                    self.emit(w["scope"], "error", {"item_id": w["item_id"],
                                                    "error": m.get("error") or f"{w['agent']} did not complete the request."})
                    self.emit(w["scope"], "status", self.status_of(w["scope"]))
                    continue
                canvas_items = _extract_code_or_text_items(reply or f"({w['agent']} finished with no text reply)")
                elapsed = round(time.time() - w["started_at"], 2)
                # Detect active (non-revoked) host-issued vl-* or att-* receipts cited in the agent's reply.
                # Marks 'cited' (a receipt was cited), never 'verified' (the hub did not verify the prose itself).
                receipt_id = None
                verification = "unverified"
                proj = ag.get("project") or w["scope"]
                vl_hits = claims.VL_RECEIPT.findall(reply)
                if vl_hits:
                    rows = ledger.read_entries(proj)
                    revoked_ids = {e.get("revokes") for e in rows if e.get("revokes")}
                    known = {
                        (e.get("receipt_id") or e.get("id"))
                        for e in rows
                        if e.get("id") not in revoked_ids
                        and (e.get("entry_type") or "").lower() != "revoke"
                        and str(e.get("verification") or "").lower() in ledger.VERIFIED_STATES
                    }
                    receipt_id = next((r for r in vl_hits if r in known), None)
                    if receipt_id:
                        verification = "cited"
                if not receipt_id and ag:
                    att = claims.receipt(self.hub.s, ag, reply)
                    if att:
                        receipt_id = att
                        verification = "cited"
                cp = append_ledger(w["scope"], w["label"], w["item_id"], item_type="text",
                                   agent=w["agent"], channel=w["channel"], verification=verification,
                                   metrics={"elapsed_s": elapsed, "provider": prov}, receipt_id=receipt_id)
                rec = ingine.append_record(w["sid"], {
                    "role": "assistant", "agent": w["agent"], "provider": prov, "text": reply, "items": canvas_items,
                    "metrics": {"elapsed_s": elapsed, "provider": prov}, "checkpoint": cp,
                    "receipt_id": receipt_id, "verification": verification,
                })
                self.emit(w["scope"], "item", {
                    "item_id": w["item_id"], "agent": w["agent"], "provider": prov, "text": reply, "items": canvas_items,
                    "metrics": {"elapsed_s": elapsed, "provider": prov}, "checkpoint": cp,
                    "receipt_id": receipt_id, "verification": verification, "ts": rec["ts"],
                })
                self.emit_ledger_update(w["scope"], entry=cp)
                self.emit(w["scope"], "done", {"item_id": w["item_id"], "agent": w["agent"]})
                self.emit(w["scope"], "status", self.status_of(w["scope"]))

    def submit(self, body):
        """Accept a prompt from Prompt Mode or an atlas-ingine pane."""
        scope = (body.get("agent") or body.get("scope") or GLOBAL_SCOPE).strip() or GLOBAL_SCOPE
        text = (body.get("text") or "").strip()
        channel = (body.get("channel") or "text").strip().lower()
        attachments = self._attachment_metas(body.get("attachments") or [])
        persona = (body.get("persona") or "").strip() or None
        model = (body.get("model") or "").strip() or None
        if not text and not attachments:
            raise ValueError("text or attachment is required")

        # Voice/text mode commands (atlas_ui_schema.json modes.creative.on_demand)
        low = text.lower().strip(" .!?")
        if scope == GLOBAL_SCOPE and low in ("all tools", "power user", "open switchboard", "show all tools"):
            return {"ok": True, "action": "mode", "mode": "power_user"}
        if scope == GLOBAL_SCOPE and low in ("show my history", "show ledger", "verified ledger"):
            return {"ok": True, "action": "ledger", "open": True}

        sid = _scope_session_id(self.hub, scope)
        project = "switchboard"
        agent_row = None
        if scope != GLOBAL_SCOPE:
            agent_row = self.hub.s.agent(scope)
            if not agent_row:
                raise LookupError(f"unknown agent {scope}")
            project = agent_row.get("project") or "unsorted"
            model = model or agent_row.get("model")

        # Record user request immediately
        req_rec = ingine.append_record(sid, {
            "role": "user", "text": text, "channel": channel,
            "attachments": [{"id": a["id"], "url": a["url"], "media_type": a["media_type"], "name": a.get("name")}
                            for a in attachments],
        })
        self.emit(scope, "request", {"text": text, "channel": channel, "attachments": req_rec["attachments"], "ts": req_rec["ts"]})

        # Global Prompt Mode: check explicit @agent / project: target first
        if scope == GLOBAL_SCOPE:
            explicit_target, stripped = self._resolve_target(text)
            if explicit_target:
                return self._route_to_switchboard_agent(scope, sid, explicit_target, stripped, channel, attachments, text)

        # Check local ingine-serve health
        h = ingine.health(self.hub.s)
        if not h["ok"]:
            if scope == GLOBAL_SCOPE:
                # 1-line notice if local media generation is requested while offline;
                # otherwise route coding/ops prompts to the Switchboard project lead.
                if MEDIA_REQUEST_RE.search(text):
                    msg = f"Local media generation is offline right now (ingine-serve at {h['url']} is not running; GPUs may be busy)."
                    rec = ingine.append_record(sid, {"role": "assistant", "agent": "atlas-ingine", "text": msg,
                                                     "items": [{"type": "text", "text": msg}]})
                    item_id = new_id("it")
                    self.emit(scope, "item", {"item_id": item_id, "agent": "atlas-ingine", "text": msg,
                                              "items": rec["items"], "ts": rec["ts"]})
                    self.emit(scope, "done", {"item_id": item_id})
                    return {"ok": True, "offline_media": True, "item_id": item_id, "text": msg}
                fallback_lead = (body.get("project") and self.hub.lead_of(body["project"])) or self.hub.lead_of("switchboard")
                if fallback_lead:
                    return self._route_to_switchboard_agent(scope, sid, fallback_lead, text, channel, attachments, text)
            msg = f"Local engine is not connected ({h['url']}). Start ingine-serve and retry."
            self.emit(scope, "error", {"error": msg})
            return {"ok": False, "error": msg, "engine": h}

        # Prevent overlapping turns on the same scope
        with self.lock:
            if scope in self.active:
                raise PermissionError("a turn is already running on this canvas; press Escape to cancel it first")
            item_id = new_id("it")
            cancel_ev = threading.Event()
            word = "writing"
            self.active[scope] = {"cancel": cancel_ev, "word": word, "started_at": time.time(), "item_id": item_id}

        if agent_row:
            self.hub.s.set_agent(scope, state="busy", last_activity=now())
        self.emit(scope, "status", {"state": "working", "word": word, "elapsed_s": 0, "item_id": item_id})

        sys_note = shared.launch_note(agent_row) if agent_row else (
            "You are Atlas Omni running locally on atlas-ingine inside Switchboard. Be concise, direct, and helpful."
        )
        msgs = self._build_messages(scope, sid, text, attachments, system_note=sys_note)
        use_model = model or h.get("model")
        url = h["url"]

        def run():
            try:
                phase = {"word": word}

                def _set_word(next_word):
                    if phase["word"] == next_word:
                        return
                    phase["word"] = next_word
                    with self.lock:
                        act = self.active.get(scope)
                        if act:
                            act["word"] = next_word
                            el = round(time.time() - act["started_at"], 1)
                        else:
                            el = 0
                    self.emit(scope, "status", {"state": "working", "word": next_word, "elapsed_s": el, "item_id": item_id})

                def on_reasoning(chunk):
                    _set_word("thinking")
                    self.emit(scope, "reasoning", {
                        "item_id": item_id,
                        "agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                        "text": chunk,
                    })

                def on_delta(chunk):
                    _set_word("writing")
                    self.emit(scope, "delta", {
                        "item_id": item_id,
                        "agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                        "text": chunk,
                    })

                def on_emerging(em):
                    self.emit(scope, "emerging", em)

                res = ingine.stream_chat(
                    url, scope, msgs, model=use_model, persona=persona, cancel_event=cancel_ev,
                    on_delta=on_delta, on_reasoning=on_reasoning, on_emerging=on_emerging,
                )
                if res["cancelled"]:
                    self.emit(scope, "error", {"item_id": item_id, "error": "Cancelled."})
                    return
                canvas_items = _extract_code_or_text_items(res["text"])
                for raw_it in res["items"]:
                    canvas_items.append(_normalize_media_item(raw_it, project, scope))
                metrics = {"elapsed_s": res["elapsed_s"], "model": res["model"], "usage": res["usage"]}
                primary_type = canvas_items[0]["type"] if canvas_items else "text"
                cp = append_ledger(scope, text[:120] or "multimodal reply", item_id, item_type=primary_type,
                                   agent=(scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                                   channel=channel, verification="unverified", metrics=metrics)
                reasoning_txt = (res.get("reasoning") or "").strip()
                rec = ingine.append_record(sid, {
                    "role": "assistant",
                    "agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                    "model": res["model"],
                    "text": res["text"],
                    "reasoning": reasoning_txt or None,
                    "items": canvas_items,
                    "metrics": metrics,
                    "checkpoint": cp,
                })
                if agent_row:
                    upd = {"state": "idle", "last_activity": now(), "last_reply_at": now(),
                           "last_text": (res["text"] or "")[:2000]}
                    if res["model"]:
                        upd["model"] = res["model"]
                    if isinstance(res["usage"], dict):
                        pt = int(res["usage"].get("prompt_tokens") or 0)
                        ct = int(res["usage"].get("completion_tokens") or 0)
                        if pt or ct:
                            upd["context_tokens"] = pt + ct
                    self.hub.s.set_agent(scope, **upd)
                self.emit(scope, "item", {
                    "item_id": item_id,
                    "agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                    "model": res["model"],
                    "text": res["text"],
                    "reasoning": reasoning_txt or None,
                    "items": canvas_items,
                    "metrics": metrics,
                    "checkpoint": cp,
                    "ts": rec["ts"],
                })
                self.emit(scope, "done", {"item_id": item_id})
            except Exception as e:
                if agent_row:
                    self.hub.s.set_agent(scope, state="idle", last_activity=now())
                self.emit(scope, "error", {"item_id": item_id, "error": str(e)[:240]})
            finally:
                with self.lock:
                    self.active.pop(scope, None)
                self.emit(scope, "status", self.status_of(scope))

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "item_id": item_id, "scope": scope, "session_id": sid, "model": use_model}
