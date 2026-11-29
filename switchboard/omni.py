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

from . import hosts, inbox, ingine, shared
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
    out = {
        "blender": bool(shutil.which("blender") or os.path.exists(os.path.expanduser("~/dev_genius/blender"))),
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
    safe = "".join(c if c.isalnum() or c in "._-" else "-" for c in (scope or GLOBAL_SCOPE))
    return os.path.join(ingine.ingine_dir(), f"ledger_{safe}.jsonl")


def read_ledger(scope=GLOBAL_SCOPE, limit=80):
    p = _ledger_path(scope)
    if not os.path.isfile(p):
        return []
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows[-limit:]


def append_ledger(scope, label, item_id, item_type="text", agent=None, channel="text",
                  verification="unverified", metrics=None, restored_from=None):
    """Monotonic append-only Verified Ledger checkpoint (never deletes)."""
    existing = read_ledger(scope, limit=500)
    seq = (existing[-1]["sequence"] + 1) if existing else 1
    cp = {
        "id": new_id("cp"),
        "sequence": seq,
        "label": (label or "checkpoint")[:140],
        "item_id": item_id,
        "item_type": item_type,
        "agent": agent,
        "channel": channel,
        "verification": verification,
        "restored_from": restored_from,
        "metrics": metrics,
        "created_at": now(),
    }
    p = _ledger_path(scope)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(cp, ensure_ascii=False, separators=(",", ":")) + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return cp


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
        self.active = {}  # scope -> {"cancel": Event, "word": str, "started_at": float, "item_id": str}
        self.watches = {}  # msg_id -> {"scope": str, "agent": str, "item_id": str, "channel": str, "label": str}
        ingine.ingine_dir()
        ingine.media_root()

    def subscribe(self, scope=GLOBAL_SCOPE):
        q = queue.Queue(maxsize=256)
        with self.lock:
            self.subs.setdefault(scope, set()).add(q)
        return q

    def unsubscribe(self, scope, q):
        with self.lock:
            s = self.subs.get(scope)
            if s:
                s.discard(q)

    def emit(self, scope, event, data):
        payload = {"event": event, "data": data, "ts": now()}
        with self.lock:
            targets = list(self.subs.get(scope) or ())
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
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

    def state(self, scope=GLOBAL_SCOPE, limit=60):
        sid = _scope_session_id(self.hub, scope)
        path = ingine.path_for(sid)
        chat = ingine.read_chat(path, limit=limit) if path else {"entries": [], "before": None, "latest": None}
        h = ingine.health(self.hub.s)
        st = self.status_of(scope)
        halt = self.hub.s.setting("halt") or None
        return {
            "scope": scope,
            "session_id": sid,
            "entries": chat["entries"],
            "ledger": read_ledger(scope),
            "engine": h,
            "status": st,
            "needs_you": _needs_you(self.hub) if scope == GLOBAL_SCOPE else None,
            "halt": halt if (scope == GLOBAL_SCOPE and halt and halt.get("active")) else None,
            "jobs": _active_jobs(self.hub) if scope == GLOBAL_SCOPE else [],
            "installed_apps": installed_apps(),
        }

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
        if system_note:
            msgs.append({"role": "system", "content": system_note})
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
            }
        self.emit(scope, "status", {"state": "working", "word": "routing", "agent": target_aid, "item_id": item_id})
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

        # 2. Mirror replies from Switchboard project leads back onto Prompt Mode canvas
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
            if m["state"] in ("done", "failed", "interrupted"):
                with self.lock:
                    self.watches.pop(mid, None)
                reply = (m.get("reply") or "").strip()
                if not reply and m["state"] == "done":
                    a = self.hub.s.agent(w["agent"])
                    reply = (a.get("last_text") or "").strip() if a else ""
                if not reply and m["state"] != "done":
                    self.emit(w["scope"], "error", {"item_id": w["item_id"],
                                                    "error": m.get("error") or f"{w['agent']} did not complete the request."})
                    self.emit(w["scope"], "status", self.status_of(w["scope"]))
                    continue
                canvas_items = _extract_code_or_text_items(reply or f"({w['agent']} finished with no text reply)")
                elapsed = round(time.time() - w["started_at"], 2)
                cp = append_ledger(w["scope"], w["label"], w["item_id"], item_type="text",
                                   agent=w["agent"], channel=w["channel"], verification="unverified",
                                   metrics={"elapsed_s": elapsed})
                rec = ingine.append_record(w["sid"], {
                    "role": "assistant", "agent": w["agent"], "text": reply, "items": canvas_items,
                    "metrics": {"elapsed_s": elapsed}, "checkpoint": cp,
                })
                self.emit(w["scope"], "item", {
                    "item_id": w["item_id"], "agent": w["agent"], "text": reply, "items": canvas_items,
                    "metrics": {"elapsed_s": elapsed}, "checkpoint": cp, "ts": rec["ts"],
                })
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
                # Owner Decision #3: 1-line notice if local media generation requested while offline;
                # otherwise seamlessly route coding/ops prompts to Switchboard lead!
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
                def on_delta(chunk):
                    self.emit(scope, "delta", {"item_id": item_id, "text": chunk})

                def on_emerging(em):
                    self.emit(scope, "emerging", em)

                res = ingine.stream_chat(
                    url, scope, msgs, model=use_model, persona=persona, cancel_event=cancel_ev,
                    on_delta=on_delta, on_emerging=on_emerging,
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
                rec = ingine.append_record(sid, {
                    "role": "assistant",
                    "agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"),
                    "model": res["model"],
                    "text": res["text"],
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
