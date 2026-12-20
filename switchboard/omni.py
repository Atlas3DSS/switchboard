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

from . import airlock, branches, claims, discovery, hosts, inbox, ingine, ledger, shared, transcript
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
    """Atomically obtain or create the canonical session ID for `scope` inside a single SQLite tx (V9-S2-03)."""
    if scope == GLOBAL_SCOPE:
        with hub.s.tx():
            cand = new_id("omni")
            hub.s.db.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES('omni_session_id', ?)",
                (json.dumps(cand),),
            )
            row = hub.s.one("SELECT value FROM settings WHERE key='omni_session_id'")
            sid = json.loads(row["value"]) if row and row.get("value") else None
            if not sid:
                hub.s.set_setting("omni_session_id", cand)
                sid = cand
            return sid
    with hub.s.tx():
        a = hub.s.agent(scope)
        if not a:
            raise LookupError(f"unknown agent {scope}")
        sid = a.get("session_id")
        if not sid:
            cand = new_id("ing")
            hub.s.db.execute(
                "UPDATE agents SET session_id=? WHERE id=? AND (session_id IS NULL OR session_id='')",
                (cand, scope),
            )
            a2 = hub.s.agent(scope)
            sid = a2.get("session_id") if a2 else cand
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
            meta = ingine.save_media(
                blob, mtype, project=project, agent=agent, name=raw.get("name"),
                uploaded_by=(agent if agent and agent != GLOBAL_SCOPE else "owner"),
                scope=agent,
            )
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


def _needs_you(hub, *, viewer=None, viewer_verified=False):
    """Oldest waiting decision or blocked-agent page for switchboard_front_end.needs_you (one at a time).
    For-information pages and progress reports stay in Power User Mode."""
    ib = inbox.items(hub, viewer=viewer, viewer_verified=viewer_verified)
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

    def recover_orphaned_claims(self):
        """Requeue native Omni messages left in state='delivering' with turn_id IS NULL and no live worker (V7-S2-02)."""
        from . import collar
        with collar._COLLAR_LOCK:
            with self.hub.s.tx():
                with self.lock:
                    live_scopes = set(self.active.keys())
                rows = self.hub.s.q(
                    "SELECT m.id, m.to_agent FROM messages m JOIN agents a ON a.id=m.to_agent "
                    "WHERE m.state='delivering' AND m.turn_id IS NULL "
                    "AND (a.mode='omni' OR a.provider='atlas-ingine')"
                )
                requeued = 0
                for r in rows:
                    if r["to_agent"] in live_scopes:
                        continue
                    cur = self.hub.s.db.execute(
                        "UPDATE messages SET state='queued', delivered_at=NULL, error=NULL "
                        "WHERE id=? AND state='delivering' AND turn_id IS NULL",
                        (r["id"],),
                    )
                    requeued += cur.rowcount
                return requeued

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

    def _panel_redacted(self, aid, viewer=None, viewer_verified=False):
        from . import collar
        # F04-OMNI-REPLY-REDACTION: never exempt "atlas-ingine" (it is a valid panel ID).
        if not aid or aid in (GLOBAL_SCOPE, "owner", "system"):
            return False
        return bool(collar.is_redacted(self.hub, aid, viewer, verified=viewer_verified))

    def _redact_checkpoint(self, cp, scope, *, viewer=None, viewer_verified=False, force=False):
        from . import collar
        if not isinstance(cp, dict):
            return cp
        actor = cp.get("actor")
        if force or self._panel_redacted(scope, viewer, viewer_verified) or self._panel_redacted(actor, viewer, viewer_verified):
            out = dict(cp)
            if out.get("label"):
                out["label"] = collar.REDACTED_MARKER
            if out.get("key"):
                out["key"] = collar.REDACTED_MARKER
            if out.get("item_id"):
                out["item_id"] = collar.REDACTED_MARKER
            if out.get("data") is not None:
                out["data"] = {}
            out["redacted"] = True
            return out
        return cp

    def _redact_canvas_entry(self, entry, scope, *, viewer=None, viewer_verified=False):
        from . import collar
        if not isinstance(entry, dict):
            return entry
        ag = entry.get("agent")
        if self._panel_redacted(scope, viewer, viewer_verified) or self._panel_redacted(ag, viewer, viewer_verified):
            out = dict(entry)
            if out.get("text"):
                out["text"] = collar.REDACTED_MARKER
            if out.get("reasoning"):
                out["reasoning"] = collar.REDACTED_MARKER
            if out.get("items") is not None:
                out["items"] = [{"type": "text", "text": collar.REDACTED_MARKER}]
            if out.get("attachments"):
                out["attachments"] = []
            # V6-S2-01: scrub nested checkpoint label/data (contains up to 120 chars of prompt text).
            if isinstance(out.get("checkpoint"), dict):
                out["checkpoint"] = self._redact_checkpoint(
                    out["checkpoint"], scope, viewer=viewer, viewer_verified=viewer_verified, force=True,
                )
            out["redacted"] = True
            return out
        if isinstance(entry.get("checkpoint"), dict):
            cp_proj = self._redact_checkpoint(entry["checkpoint"], scope, viewer=viewer, viewer_verified=viewer_verified)
            if cp_proj is not entry["checkpoint"]:
                return {**entry, "checkpoint": cp_proj}
        return entry

    def _redact_ledger_entry(self, entry, scope, *, viewer=None, viewer_verified=False):
        from . import collar
        if not isinstance(entry, dict):
            return entry
        actor = entry.get("actor")
        if self._panel_redacted(scope, viewer, viewer_verified) or self._panel_redacted(actor, viewer, viewer_verified):
            out = dict(entry)
            if out.get("label"):
                out["label"] = collar.REDACTED_MARKER
            # F04-OMNI-REPLY-REDACTION + V6-S2-01: mask key & item_id (may hold file paths/commands/errors).
            if out.get("key"):
                out["key"] = collar.REDACTED_MARKER
            if out.get("item_id"):
                out["item_id"] = collar.REDACTED_MARKER
            if out.get("data") is not None:
                out["data"] = {}
            out["redacted"] = True
            return out
        return entry

    def project_event(self, scope, event, data, *, viewer=None, viewer_verified=False):
        """Apply viewer-aware collar redaction to an Omni SSE event under `_COLLAR_LOCK`; returns None to suppress (V6-S2-01)."""
        from . import collar
        with collar._COLLAR_LOCK:
            ag = data.get("agent") if isinstance(data, dict) else None
            red = self._panel_redacted(scope, viewer, viewer_verified) or self._panel_redacted(ag, viewer, viewer_verified)
            if event == "ledger" and isinstance(data, dict):
                if red:
                    return {**data, "entry": None, "entries": []}
                # F04-OMNI-REPLY-REDACTION + V6-S2-01: redact per-entry authors even on global ledger SSE.
                out = dict(data)
                if isinstance(out.get("entry"), dict):
                    out["entry"] = self._redact_ledger_entry(
                        out["entry"], scope, viewer=viewer, viewer_verified=viewer_verified,
                    )
                if isinstance(out.get("entries"), list):
                    out["entries"] = [
                        self._redact_ledger_entry(e, scope, viewer=viewer, viewer_verified=viewer_verified)
                        for e in out["entries"]
                    ]
                if isinstance(out.get("ledger"), list):
                    out["ledger"] = [
                        self._redact_ledger_entry(e, scope, viewer=viewer, viewer_verified=viewer_verified)
                        for e in out["ledger"]
                    ]
                return out
            if not red:
                if isinstance(data, dict):
                    out = None
                    if isinstance(data.get("checkpoint"), dict):
                        cp_proj = self._redact_checkpoint(
                            data["checkpoint"], scope, viewer=viewer, viewer_verified=viewer_verified,
                        )
                        if cp_proj is not data["checkpoint"]:
                            out = dict(data)
                            out["checkpoint"] = cp_proj
                    for list_key in ("entries", "ledger"):
                        if isinstance(data.get(list_key), list):
                            proj_list = [
                                self._redact_ledger_entry(e, scope, viewer=viewer, viewer_verified=viewer_verified)
                                for e in data[list_key]
                            ]
                            if out is None:
                                out = dict(data)
                            out[list_key] = proj_list
                    if out is not None:
                        return out
                return data
            if event in ("delta", "reasoning", "emerging"):
                return None
            if event in ("item", "request") and isinstance(data, dict):
                out = dict(data)
                if "text" in out:
                    out["text"] = collar.REDACTED_MARKER
                if "reasoning" in out:
                    out["reasoning"] = None
                if "items" in out:
                    out["items"] = [{"type": "text", "text": collar.REDACTED_MARKER}]
                if "attachments" in out:
                    out["attachments"] = []
                # V6-S2-01: mask nested checkpoint label/data on redacted item events.
                if isinstance(out.get("checkpoint"), dict):
                    out["checkpoint"] = self._redact_checkpoint(
                        out["checkpoint"], scope, viewer=viewer, viewer_verified=viewer_verified, force=True,
                    )
                out["redacted"] = True
                return out
            if event == "error" and isinstance(data, dict):
                return {**data, "error": collar.REDACTED_MARKER, "redacted": True}
            return data

    def state(self, scope=GLOBAL_SCOPE, limit=60, project=None, *, viewer=None, viewer_verified=False):
        from . import collar
        sid = _scope_session_id(self.hub, scope)
        path = ingine.path_for(sid)
        with collar._COLLAR_LOCK:
            chat = ingine.read_chat(path, limit=limit) if path else {"entries": [], "before": None, "latest": None}
            chat_entries = [
                self._redact_canvas_entry(e, scope, viewer=viewer, viewer_verified=viewer_verified)
                for e in chat["entries"]
            ]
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
            entries = [
                self._redact_ledger_entry(e, scope, viewer=viewer, viewer_verified=viewer_verified)
                for e in entries
            ]
            mstate = ledger.materialized_state(ledger_scope)
            branch_scope = project if (project and project != GLOBAL_SCOPE) else None
            recent_branches = branches.list_searches(limit=6, scope=branch_scope)
            ny = _needs_you(self.hub, viewer=viewer, viewer_verified=viewer_verified) if scope == GLOBAL_SCOPE else None
        return {
            "scope": scope,
            "session_id": sid,
            "entries": chat_entries,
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
            "needs_you": ny,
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

    def _attachment_metas(self, attachment_ids, *, viewer=None, viewer_verified=False, me=None):
        """Resolve upload/media attachments enforcing current collar and project authorization (V5-S2-03)."""
        from . import barrier as _barrier, collar as _collar
        out = []
        eff_me = me
        if eff_me is None and viewer_verified and viewer:
            cand = self.hub.s.agent(viewer)
            if cand and not _barrier.unlimited(cand["project"]):
                eff_me = cand
        elif eff_me is not None and _barrier.unlimited(eff_me.get("project")):
            eff_me = None
        with _collar._COLLAR_LOCK:
            for uid in attachment_ids or ():
                p, mt = upload_path(uid)
                if p:
                    if hasattr(self.hub, "upload_access_error"):
                        if self.hub.upload_access_error(
                            uid, viewer=viewer, viewer_verified=viewer_verified, me=eff_me,
                        ):
                            continue
                    out.append({"id": uid, "url": f"/api/uploads/{uid}", "path": p, "media_type": mt})
                    continue
                mm, mstatus = ingine.media_meta_checked(uid)
                if mstatus == "ok" and mm:
                    if hasattr(self.hub, "_media_access_error"):
                        if self.hub._media_access_error(
                            mm, viewer=viewer, viewer_verified=viewer_verified, me=eff_me,
                        ):
                            continue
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

    def _route_to_switchboard_agent(self, scope, sid, target_aid, text, channel, attachments, label,
                                    *, sender="owner", viewer_verified=False, expected_gen=None):
        """Send prompt silently to a Switchboard agent/lead preserving authenticated sender identity (F01-OMNI-SENDER),
        authorizing attachments for `target_aid` under `_COLLAR_LOCK`, preserving collar generation + media_ids into
        `Hub.send()`'s atomic enqueue tx (V9-S2-02), and respecting `_COLLAR_LOCK -> store.lock -> omni.lock` (V9-S2-01)."""
        from . import collar
        with collar._COLLAR_LOCK:
            if expected_gen is not None and collar.generation(self.hub) != expected_gen:
                raise PermissionError("collar generation changed before omni routing")
            target_atts = self._attachment_metas(
                [a["id"] for a in (attachments or ()) if isinstance(a, dict) and a.get("id")],
                viewer=target_aid, viewer_verified=True,
            )
            route_gen = collar.generation(self.hub)
        upload_ids = [a["id"] for a in target_atts if a["id"].startswith("u-")]
        media_ids = [a["id"] for a in target_atts if not a["id"].startswith("u-")]
        extra_refs = [a["path"] for a in target_atts if not a["id"].startswith("u-") and a.get("path")]
        body = text + ("\n\n[Attached files: " + ", ".join(extra_refs) + "]" if extra_refs else "")
        from_val = sender or "owner"
        res = self.hub.send(
            {"to": target_aid, "body": body, "from": from_val, "attachments": upload_ids},
            viewer=(None if from_val == "owner" else from_val),
            viewer_verified=(bool(viewer_verified) if from_val != "owner" else False),
            expected_gen=route_gen,
            media_ids=media_ids,
        )
        mid = res["message"]["id"]
        item_id = new_id("it")
        # V9-S2-01: perform store read BEFORE acquiring self.lock (strict _COLLAR_LOCK -> store.lock -> omni.lock order).
        ag = self.hub.s.agent(target_aid) or {}
        baseline_text = (ag.get("last_text") or "").strip()
        prov = ag.get("provider") or "agent"
        with self.lock:
            self.watches[mid] = {
                "scope": scope, "sid": sid, "agent": target_aid, "item_id": item_id,
                "channel": channel, "label": label[:120], "started_at": time.time(),
                "last_stream_text": "", "last_state": "queued",
                "baseline_text": baseline_text,
            }
        self.emit(scope, "status", {"state": "working", "word": f"{target_aid} ({prov})", "agent": target_aid,
                                    "provider": prov, "item_id": item_id})
        return {"ok": True, "routed_to": target_aid, "message_id": mid, "item_id": item_id, "scope": scope}

    def poll_watches(self):
        """Check replies to prompts routed to Switchboard project leads and deliver queued sb-send messages
        addressed to native atlas-ingine agents."""
        from . import collar, nodes
        # V7-S2-02: only a hub that actually bound its listening HTTP socket recovers orphaned claims.
        if getattr(self.hub, "_http_bound", False):
            self.recover_orphaned_claims()
        # 1. Deliver queued messages addressed to mode='omni' (atlas-ingine) agents
        for a in self.hub.s.agents():
            if a.get("mode") != "omni" or a.get("paused"):
                continue
            aid = a["id"]
            claimed = None
            is_sterile = False
            atts = []
            claim_gen = None
            reserved = None
            # F08-F09a + F13b + V5-S2-01 + V6-S2-08: atomically refresh briefs, check current inbound admission +
            # sterile mode, reserve canvas, and verify rowcount == 1 on conditional claim in one critical section.
            with collar._COLLAR_LOCK:
                with self.hub.s.tx():
                    with self.lock:
                        busy = aid in self.active
                    if busy:
                        continue
                    m = self.hub.s.one(
                        "SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at LIMIT 1",
                        (aid,),
                    )
                    if not m:
                        continue
                    ok_b, m, err_b = nodes.refresh_queued_brief(self.hub, m)
                    if not ok_b:
                        self.hub.s.db.execute(
                            "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                            (err_b, m["id"]),
                        )
                        continue
                    try:
                        atts = json.loads(m.get("attachments") or "[]")
                    except (TypeError, ValueError):
                        atts = []
                    frm = m.get("from_agent")
                    is_owner = frm in (None, "owner")
                    sender_id = None if frm in (None, "owner", "system") else frm
                    try:
                        inbound_sterile = bool(collar.check_inbound(
                            self.hub, sender_id, aid, is_owner=is_owner,
                            text=m.get("body") or "", attachments=atts,
                        ))
                    except PermissionError as e:
                        self.hub.s.db.execute(
                            "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                            (str(e), m["id"]),
                        )
                        continue
                    is_sterile = bool(m.get("sterile") or inbound_sterile)
                    if inbound_sterile and not m.get("sterile"):
                        self.hub.s.db.execute("UPDATE messages SET sterile=1 WHERE id=? AND state='queued'", (m["id"],))
                    cur_claim = self.hub.s.db.execute(
                        "UPDATE messages SET state='delivering', delivered_at=?, attempts=attempts+1 "
                        "WHERE id=? AND state='queued'",
                        (now(), m["id"]),
                    )
                    if cur_claim.rowcount != 1:
                        continue
                    item_id = new_id("it")
                    cancel_ev = threading.Event()
                    with self.lock:
                        if aid in self.active:
                            raise RuntimeError("concurrent omni reservation conflict")
                        self.active[aid] = {"cancel": cancel_ev, "word": "writing", "started_at": time.time(), "item_id": item_id}
                    reserved = {"item_id": item_id, "cancel": cancel_ev}
                    claim_gen = collar.generation(self.hub)
                    claimed = dict(m, sterile=1 if is_sterile else 0)
                    al_env, al_meta = airlock.prepare_delivery(
                        self.hub.s, claimed, recipient=a, sterile=is_sterile, persist=True,
                    )
                    claimed["airlock_meta"] = json.dumps(al_meta, sort_keys=True)
                    claimed["_airlock_envelope"] = al_env
            if not claimed:
                continue
            body = claimed["body"] or ""
            if is_sterile:
                # F08-F09a: preserve sterile trigger bytes verbatim (zero peer prefix, zero attachments).
                atts = []
            else:
                if claimed.get("from_agent") and claimed["from_agent"] != "owner":
                    body = f"[from {claimed['from_agent']} via sb] {body}"
                if claimed.get("_airlock_envelope"):
                    body = airlock.wrap_text(claimed["_airlock_envelope"], body)

            mid_claimed = claimed["id"]

            def _on_complete(ok, *, reply=None, error=None, cancelled=False, requeue=False, _mid=mid_claimed):
                if requeue:
                    self.hub.s.x(
                        "UPDATE messages SET state='queued', delivered_at=NULL, error=NULL "
                        "WHERE id=? AND state='delivering'",
                        (_mid,),
                    )
                elif ok:
                    self.hub.s.x(
                        "UPDATE messages SET state='done', finished_at=?, reply=? "
                        "WHERE id=? AND state='delivering'",
                        (now(), (reply or "")[:20000], _mid),
                    )
                elif cancelled:
                    self.hub.s.x(
                        "UPDATE messages SET state='interrupted', finished_at=?, error=? "
                        "WHERE id=? AND state='delivering'",
                        (now(), error or "Cancelled.", _mid),
                    )
                else:
                    self.hub.s.x(
                        "UPDATE messages SET state='failed', finished_at=?, error=? "
                        "WHERE id=? AND state='delivering'",
                        (now(), (error or "atlas-ingine turn failed")[:2000], _mid),
                    )

            try:
                res = self.submit(
                    {"agent": aid, "text": body, "channel": "agent", "attachments": atts},
                    actor=(claimed.get("from_agent") or "owner"),
                    viewer_verified=(claimed.get("from_agent") not in (None, "owner", "system")),
                    recipient_viewer=aid,
                    sterile=is_sterile,
                    expected_gen=claim_gen,
                    pre_reserved=reserved,
                    on_complete=_on_complete,
                    airlock_applied=True,
                )
            except PermissionError:
                with self.lock:
                    if self.active.get(aid, {}).get("item_id") == reserved["item_id"]:
                        self.active.pop(aid, None)
                self.hub.s.x(
                    "UPDATE messages SET state='queued', delivered_at=NULL, error=NULL "
                    "WHERE id=? AND state='delivering'",
                    (mid_claimed,),
                )
                continue
            except Exception as e:
                with self.lock:
                    if self.active.get(aid, {}).get("item_id") == reserved["item_id"]:
                        self.active.pop(aid, None)
                self.hub.s.x(
                    "UPDATE messages SET state='failed', error=?, finished_at=? "
                    "WHERE id=? AND state='delivering'",
                    (str(e)[:2000], now(), mid_claimed),
                )
                continue
            if not res.get("ok"):
                with self.lock:
                    if self.active.get(aid, {}).get("item_id") == reserved["item_id"]:
                        self.active.pop(aid, None)
                self.hub.s.x(
                    "UPDATE messages SET state='failed', error=?, finished_at=? WHERE id=? AND state='delivering'",
                    (res.get("error") or "atlas-ingine offline", now(), mid_claimed),
                )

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
                # F04-OMNI-REPLY-REDACTION + V6-S2-01: check source panel collar under _COLLAR_LOCK before streaming deltas.
                with collar._COLLAR_LOCK:
                    target_red = self._panel_redacted(w["agent"], None, False)
                live_text = ""
                if m["state"] == "delivered" and not target_red:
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
                    with collar._COLLAR_LOCK:
                        still_red = self._panel_redacted(w["agent"], None, False)
                    if not still_red:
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
                with collar._COLLAR_LOCK:
                    target_red = self._panel_redacted(w["agent"], None, False)
                if target_red:
                    if m["state"] != "done":
                        self.emit(w["scope"], "error", {"item_id": w["item_id"], "agent": w["agent"],
                                                        "error": collar.REDACTED_MARKER, "redacted": True})
                        self.emit(w["scope"], "status", self.status_of(w["scope"]))
                        continue
                    elapsed = round(time.time() - w["started_at"], 2)
                    red_items = [{"type": "text", "text": collar.REDACTED_MARKER}]
                    rec = ingine.append_record(w["sid"], {
                        "role": "assistant", "agent": w["agent"], "provider": prov,
                        "text": collar.REDACTED_MARKER, "items": red_items,
                        "metrics": {"elapsed_s": elapsed, "provider": prov}, "redacted": True,
                    })
                    self.emit(w["scope"], "item", {
                        "item_id": w["item_id"], "agent": w["agent"], "provider": prov,
                        "text": collar.REDACTED_MARKER, "items": red_items,
                        "metrics": {"elapsed_s": elapsed, "provider": prov},
                        "redacted": True, "ts": rec["ts"],
                    })
                    self.emit(w["scope"], "done", {"item_id": w["item_id"], "agent": w["agent"]})
                    self.emit(w["scope"], "status", self.status_of(w["scope"]))
                    continue
                reply = (m.get("reply") or "").strip()
                if not reply and m["state"] == "done":
                    reply = (ag.get("last_text") or "").strip()
                if not reply and m["state"] != "done":
                    # F04-OMNI-REPLY-REDACTION: attach source panel ID so SSE delivery redacts if panel is blinded.
                    self.emit(w["scope"], "error", {"item_id": w["item_id"], "agent": w["agent"],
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
                with collar._COLLAR_LOCK:
                    if self._panel_redacted(w["agent"], None, False):
                        red_items = [{"type": "text", "text": collar.REDACTED_MARKER}]
                        rec = ingine.append_record(w["sid"], {
                            "role": "assistant", "agent": w["agent"], "provider": prov,
                            "text": collar.REDACTED_MARKER, "items": red_items,
                            "metrics": {"elapsed_s": elapsed, "provider": prov}, "redacted": True,
                        })
                        self.emit(w["scope"], "item", {
                            "item_id": w["item_id"], "agent": w["agent"], "provider": prov,
                            "text": collar.REDACTED_MARKER, "items": red_items,
                            "metrics": {"elapsed_s": elapsed, "provider": prov},
                            "redacted": True, "ts": rec["ts"],
                        })
                        self.emit(w["scope"], "done", {"item_id": w["item_id"], "agent": w["agent"]})
                        self.emit(w["scope"], "status", self.status_of(w["scope"]))
                        continue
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

    def submit(self, body, *, actor=None, viewer_verified=False, recipient_viewer=None,
               sterile=False, expected_gen=None, pre_reserved=None, on_complete=None,
               check_sender_egress=False, airlock_applied=False):
        """Accept a prompt from Prompt Mode or an atlas-ingine pane.

        Enforces recipient inbound collar/lock admission (`V6-S2-10`), sterile bypass (`F08-F09a`),
        generation freshness (`F13b`), atomic canvas reservation & finish callback (`V6-S2-08`),
        and blinded-panel output redaction (`F04-OMNI-REPLY-REDACTION` / `V6-S2-01`).
        """
        from . import airlock, collar
        scope = (body.get("agent") or body.get("scope") or GLOBAL_SCOPE).strip() or GLOBAL_SCOPE
        text = (body.get("text") or "").strip()
        channel = (body.get("channel") or "text").strip().lower()
        sender = actor or body.get("from") or "owner"
        is_owner = sender in (None, "owner")
        airlock.reject_agent_bypass_keys(body, is_owner=is_owner)
        sender_id = None if sender in (None, "owner", "system") else sender
        raw_att_ids = body.get("attachments") or []
        req_persona = (body.get("persona") or "").strip() or None
        req_model = (body.get("model") or "").strip() or None
        persona = req_persona
        model = req_model
        pinned_model = None

        eff_sterile = bool(sterile)
        project = "switchboard"
        agent_row = None

        # V6-S2-10 + F08-F09a + F13b: verify generation, sender egress, recipient inbound admission, and attachments under _COLLAR_LOCK.
        blen = len(text.encode("utf-8"))
        with collar._COLLAR_LOCK:
            if expected_gen is not None and collar.generation(self.hub) != expected_gen:
                raise PermissionError("collar generation changed before omni submission")
            if check_sender_egress and sender_id:
                collar.check_egress(self.hub, sender_id, "omni", byte_len=blen)
            if scope != GLOBAL_SCOPE:
                agent_row = self.hub.s.agent(scope)
                if not agent_row:
                    raise LookupError(f"unknown agent {scope}")
                project = agent_row.get("project") or "unsorted"
                pinned_model = agent_row.get("model")
                inbound_sterile = bool(collar.check_inbound(
                    self.hub, sender_id, scope, is_owner=is_owner,
                    text=text, attachments=raw_att_ids,
                ))
                eff_sterile = bool(eff_sterile or inbound_sterile)
                if eff_sterile and not sterile and pre_reserved is not None:
                    raise PermissionError("collar tightened to sterile before omni submission")
            if eff_sterile:
                # F08-F09a: direct and queued sterile turns strip caller-supplied persona/model/attachments.
                attachments = []
                persona = None
                model = pinned_model
            else:
                model = req_model or pinned_model
                att_viewer = recipient_viewer if recipient_viewer is not None else (
                    scope if scope != GLOBAL_SCOPE else (None if sender == "owner" else sender)
                )
                att_verified = True if (recipient_viewer is not None or scope != GLOBAL_SCOPE) else (
                    bool(viewer_verified) if sender != "owner" else False
                )
                attachments = self._attachment_metas(
                    raw_att_ids, viewer=att_viewer, viewer_verified=att_verified,
                )
            if not text and not attachments:
                raise ValueError("text or attachment is required")
            submit_gen = collar.generation(self.hub)

        # Voice/text mode commands (atlas_ui_schema.json modes.creative.on_demand)
        low = text.lower().strip(" .!?")
        if scope == GLOBAL_SCOPE and low in ("all tools", "power user", "open switchboard", "show all tools"):
            return {"ok": True, "action": "mode", "mode": "power_user"}
        if scope == GLOBAL_SCOPE and low in ("show my history", "show ledger", "verified ledger"):
            return {"ok": True, "action": "ledger", "open": True}

        sid = _scope_session_id(self.hub, scope)

        # Global Prompt Mode: check explicit @agent / project: target before recording or checking ingine
        if scope == GLOBAL_SCOPE:
            explicit_target, stripped = self._resolve_target(text)
            if explicit_target:
                with collar._COLLAR_LOCK:
                    if collar.generation(self.hub) != submit_gen:
                        raise PermissionError("collar generation changed before omni routing")
                    if check_sender_egress and sender_id:
                        collar.check_egress(self.hub, sender_id, "omni", byte_len=blen)
                    req_rec = ingine.append_record(sid, {
                        "role": "user", "text": text, "channel": channel,
                        "attachments": [{"id": a["id"], "url": a["url"], "media_type": a["media_type"], "name": a.get("name")}
                                        for a in attachments],
                    })
                self.emit(scope, "request", {"text": text, "channel": channel, "attachments": req_rec["attachments"], "ts": req_rec["ts"]})
                return self._route_to_switchboard_agent(
                    scope, sid, explicit_target, stripped, channel, attachments, text,
                    sender=sender, viewer_verified=viewer_verified, expected_gen=submit_gen,
                )

        # Check local ingine-serve health
        if not airlock_applied and not eff_sterile and sender_id:
            text, al_spoof = airlock.sanitize_body(text)
            al_meta = airlock.evaluate(
                self.hub.s, sender_id, scope, text,
                recipient_agent=(agent_row or {"id": scope, "project": project}),
                spoof_stripped=al_spoof,
            )
            if al_meta.get("active") and al_meta.get("envelope"):
                text = airlock.wrap_text(al_meta["envelope"], text)
        h = ingine.health(self.hub.s)
        if not h["ok"]:
            if scope == GLOBAL_SCOPE:
                with collar._COLLAR_LOCK:
                    if collar.generation(self.hub) != submit_gen:
                        raise PermissionError("collar generation changed before omni routing")
                    if check_sender_egress and sender_id:
                        collar.check_egress(self.hub, sender_id, "omni", byte_len=blen)
                    req_rec = ingine.append_record(sid, {
                        "role": "user", "text": text, "channel": channel,
                        "attachments": [{"id": a["id"], "url": a["url"], "media_type": a["media_type"], "name": a.get("name")}
                                        for a in attachments],
                    })
                self.emit(scope, "request", {"text": text, "channel": channel, "attachments": req_rec["attachments"], "ts": req_rec["ts"]})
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
                    return self._route_to_switchboard_agent(
                        scope, sid, fallback_lead, text, channel, attachments, text,
                        sender=sender, viewer_verified=viewer_verified, expected_gen=submit_gen,
                    )
            msg = f"Local engine is not connected ({h['url']}). Start ingine-serve and retry."
            self.emit(scope, "error", {"agent": (scope if scope != GLOBAL_SCOPE else "atlas-ingine"), "error": msg})
            return {"ok": False, "error": msg, "engine": h}

        # F08-F09a + F13b + V6-S2-08: verify admission/generation and reserve canvas atomically.
        # Transcript append is deferred into `run()` strictly AFTER the final locked generation check passes
        # so a generation drift before worker dispatch can NEVER leave a stale brief in destination chat history,
        # and any allocation / transcript write / startup failure releases `self.active[scope]` immediately (V7-S2-01).
        with collar._COLLAR_LOCK:
            if collar.generation(self.hub) != submit_gen:
                raise PermissionError("collar generation changed before omni dispatch")
            if check_sender_egress and sender_id:
                collar.check_egress(self.hub, sender_id, "omni", byte_len=blen)
            if scope != GLOBAL_SCOPE:
                inbound_now = bool(collar.check_inbound(
                    self.hub, sender_id, scope, is_owner=is_owner,
                    text=text, attachments=([] if eff_sterile else raw_att_ids),
                ))
                if inbound_now and not eff_sterile:
                    raise PermissionError("collar tightened to sterile before omni dispatch")
            if eff_sterile:
                # F08-F09a: sterile trigger bypasses ordinary builder (zero launch note, ledger, history, or attachments).
                msgs = [{"role": "user", "content": text}]
            else:
                sys_note = shared.launch_note(agent_row) if agent_row else (
                    "You are Atlas Omni running locally on atlas-ingine inside Switchboard. Be concise, direct, and helpful."
                )
                msgs = self._build_messages(scope, sid, text, attachments, system_note=sys_note)
            if pre_reserved is not None:
                item_id = pre_reserved["item_id"]
                cancel_ev = pre_reserved["cancel"]
                word = "writing"
            else:
                with self.lock:
                    if scope in self.active:
                        raise PermissionError("a turn is already running on this canvas; press Escape to cancel it first")
                    item_id = new_id("it")
                    cancel_ev = threading.Event()
                    word = "writing"
                    self.active[scope] = {"cancel": cancel_ev, "word": word, "started_at": time.time(), "item_id": item_id}

        # V7-S2-01: cleanup guard begins IMMEDIATELY upon reserving `self.active[scope]` (before allocating
        # `ready_ev`, `startup_state`, or `Thread`), so any failure releases the reservation deterministically.
        try:
            use_model = model or h.get("model")
            url = h["url"]
            ready_ev = threading.Event()
            startup_state = {"err": None, "requeued": False}
            att_summary = [
                {"id": a["id"], "url": a["url"], "media_type": a["media_type"], "name": a.get("name")}
                for a in attachments
            ]

            def run():
                done_cb_called = False
                agent_label = scope if scope != GLOBAL_SCOPE else "atlas-ingine"
                try:
                    # F13b + F08-F09a: final locked generation + admission verification BEFORE writing transcript or calling ingine.
                    with collar._COLLAR_LOCK:
                        if collar.generation(self.hub) != submit_gen:
                            if on_complete:
                                done_cb_called = True
                                startup_state["requeued"] = True
                                on_complete(False, requeue=True)
                            else:
                                startup_state["err"] = PermissionError("collar generation changed before omni dispatch")
                            if agent_row:
                                self.hub.s.set_agent(scope, state="idle", last_activity=now())
                            return
                        if check_sender_egress and sender_id:
                            try:
                                collar.check_egress(self.hub, sender_id, "omni", byte_len=blen)
                            except PermissionError as pe:
                                if on_complete:
                                    done_cb_called = True
                                    startup_state["requeued"] = True
                                    on_complete(False, requeue=True)
                                else:
                                    startup_state["err"] = pe
                                if agent_row:
                                    self.hub.s.set_agent(scope, state="idle", last_activity=now())
                                return
                        if scope != GLOBAL_SCOPE:
                            try:
                                inbound_now = bool(collar.check_inbound(
                                    self.hub, sender_id, scope, is_owner=is_owner,
                                    text=text, attachments=([] if eff_sterile else raw_att_ids),
                                ))
                                if inbound_now and not eff_sterile:
                                    raise PermissionError("collar tightened to sterile")
                            except PermissionError as pe:
                                if on_complete:
                                    done_cb_called = True
                                    startup_state["requeued"] = True
                                    on_complete(False, requeue=True)
                                else:
                                    startup_state["err"] = pe
                                if agent_row:
                                    self.hub.s.set_agent(scope, state="idle", last_activity=now())
                                return
                        scope_redacted_req = self._panel_redacted(scope, None, False)
                        req_rec = ingine.append_record(sid, {
                            "role": "user", "text": text, "channel": channel,
                            "attachments": att_summary, "source_gen": submit_gen,
                        })
                        if agent_row:
                            self.hub.s.set_agent(scope, state="busy", last_activity=now())

                    if scope_redacted_req:
                        self.emit(scope, "request", {"agent": agent_label, "text": collar.REDACTED_MARKER,
                                                     "channel": channel, "attachments": [], "redacted": True, "ts": req_rec["ts"]})
                    else:
                        self.emit(scope, "request", {"agent": agent_label, "text": text, "channel": channel,
                                                     "attachments": req_rec["attachments"], "ts": req_rec["ts"]})
                    self.emit(scope, "status", {"state": "working", "word": word, "elapsed_s": 0, "item_id": item_id})
                    ready_ev.set()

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
                        with collar._COLLAR_LOCK:
                            if self._panel_redacted(scope, None, False):
                                return
                        self.emit(scope, "reasoning", {
                            "item_id": item_id,
                            "agent": agent_label,
                            "text": chunk,
                        })

                    def on_delta(chunk):
                        _set_word("writing")
                        with collar._COLLAR_LOCK:
                            if self._panel_redacted(scope, None, False):
                                return
                        self.emit(scope, "delta", {
                            "item_id": item_id,
                            "agent": agent_label,
                            "text": chunk,
                        })

                    def on_emerging(em):
                        with collar._COLLAR_LOCK:
                            if self._panel_redacted(scope, None, False):
                                return
                        self.emit(scope, "emerging", em)

                    stream_kw = {
                        "model": use_model, "persona": (None if eff_sterile else persona), "cancel_event": cancel_ev,
                        "on_delta": on_delta, "on_reasoning": on_reasoning, "on_emerging": on_emerging,
                    }
                    if eff_sterile:
                        stream_kw["sterile"] = True
                    res = ingine.stream_chat(url, scope, msgs, **stream_kw)
                    if res["cancelled"]:
                        if agent_row:
                            self.hub.s.set_agent(scope, state="idle", last_activity=now())
                        if on_complete:
                            done_cb_called = True
                            on_complete(False, error="Cancelled.", cancelled=True)
                        self.emit(scope, "error", {"item_id": item_id, "agent": agent_label, "error": "Cancelled."})
                        return
                    canvas_items = _extract_code_or_text_items(res["text"])
                    for raw_it in res["items"]:
                        canvas_items.append(_normalize_media_item(raw_it, project, scope))
                    metrics = {"elapsed_s": res["elapsed_s"], "model": res["model"], "usage": res["usage"]}
                    primary_type = canvas_items[0]["type"] if canvas_items else "text"
                    cp = append_ledger(scope, text[:120] or "multimodal reply", item_id, item_type=primary_type,
                                       agent=agent_label,
                                       channel=channel, verification="unverified", metrics=metrics)
                    reasoning_txt = (res.get("reasoning") or "").strip()
                    rec = ingine.append_record(sid, {
                        "role": "assistant",
                        "agent": agent_label,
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
                    if on_complete:
                        done_cb_called = True
                        on_complete(True, reply=res["text"])
                    with collar._COLLAR_LOCK:
                        is_red_out = self._panel_redacted(scope, None, False)
                    if is_red_out:
                        self.emit(scope, "item", {
                            "item_id": item_id,
                            "agent": agent_label,
                            "model": res["model"],
                            "text": collar.REDACTED_MARKER,
                            "reasoning": None,
                            "items": [{"type": "text", "text": collar.REDACTED_MARKER}],
                            "metrics": metrics,
                            "redacted": True,
                            "ts": rec["ts"],
                        })
                    else:
                        self.emit(scope, "item", {
                            "item_id": item_id,
                            "agent": agent_label,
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
                    if not ready_ev.is_set() and on_complete is None:
                        startup_state["err"] = e
                    if agent_row:
                        self.hub.s.set_agent(scope, state="idle", last_activity=now())
                    if on_complete and not done_cb_called:
                        done_cb_called = True
                        on_complete(False, error=str(e)[:240])
                    with collar._COLLAR_LOCK:
                        err_red = self._panel_redacted(scope, None, False)
                    self.emit(scope, "error", {
                        "item_id": item_id,
                        "agent": agent_label,
                        "error": (collar.REDACTED_MARKER if err_red else str(e)[:240]),
                        **({"redacted": True} if err_red else {}),
                    })
                finally:
                    with self.lock:
                        if self.active.get(scope, {}).get("item_id") == item_id:
                            self.active.pop(scope, None)
                    ready_ev.set()
                    self.emit(scope, "status", self.status_of(scope))

            t = threading.Thread(target=run, daemon=True)
            t.start()
        except BaseException:
            with self.lock:
                if self.active.get(scope, {}).get("item_id") == item_id:
                    self.active.pop(scope, None)
            if agent_row:
                try:
                    self.hub.s.set_agent(scope, state="idle", last_activity=now())
                except Exception:
                    pass
            raise
        if not ready_ev.is_set() and t.is_alive():
            ready_ev.wait(timeout=2.0)
        if startup_state["err"] is not None:
            raise startup_state["err"]
        return {"ok": True, "item_id": item_id, "scope": scope, "session_id": sid, "model": use_model,
                **({"requeued": True} if startup_state["requeued"] else {})}
