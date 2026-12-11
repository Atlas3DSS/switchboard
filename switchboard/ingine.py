"""Native local `atlas-ingine` provider: speaks directly to local ingine-serve HTTP/SSE (127.0.0.1:8003,
atlas-omni-ipc/v1) with per-agent KV namespace headers, Switchboard-owned JSONL transcripts, and local media
storage. Zero PTY/xterm shims, zero GPU auto-launch, zero cloud upload; Python standard library only.
"""
import base64
import http.client
import json
import os
import shutil
import threading
import time
import urllib.parse
import uuid

from .store import STATE, epoch, iso_from_epoch, new_id, now, private_dir

PROVIDER = "atlas-ingine"
DEFAULT_URL = "http://127.0.0.1:8003"
PROTOCOL = "atlas-omni-ipc/v1"
APP_NAME = "switchboard"
HEALTH_TTL_S = 15.0
TEXT_CAP = 30000
MAX_CHAT_IMAGES = 16
MAX_MEDIA_BYTES = 200 * 1024 * 1024

MEDIA_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "model/gltf-binary": ".glb",
    "model/gltf+json": ".gltf",
    "model/stl": ".stl",
    "application/octet-stream": ".bin",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
}
EXT_TO_MEDIA = {}
for _mt, _ext in MEDIA_TYPES.items():
    EXT_TO_MEDIA.setdefault(_ext, _mt)

_health_lock = threading.Lock()
_health_cache = {}  # url -> (checked_at, dict)


def _state_root():
    return os.path.expanduser(os.environ.get("SB_STATE", STATE))


def ingine_dir():
    d = os.path.join(_state_root(), "ingine")
    private_dir(d)
    return d


def media_root():
    d = os.path.join(_state_root(), "media")
    private_dir(d)
    return d


def endpoint_url(store=None):
    """Configured local ingine-serve URL (env override > hub setting > default 127.0.0.1:8003)."""
    env = (os.environ.get("ATLAS_INGINE_URL") or "").strip()
    if env:
        return env.rstrip("/")
    cfg = (store.setting("ingine", {}) if store else {}) or {}
    u = (cfg.get("url") or DEFAULT_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or "").lower()
    if not cfg.get("allow_remote") and host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"atlas-ingine endpoint must be loopback by default (got {u!r})")
    return u


def headers(scope, extra=None):
    """Shared-daemon IPC headers isolating KV prefix cache per Switchboard scope."""
    h = {
        "X-Atlas-Client-Scope": f"switchboard:{scope}",
        "X-Atlas-App": APP_NAME,
        "X-Atlas-Protocol": PROTOCOL,
    }
    if extra:
        h.update(extra)
    return h


def _conn_for(url, timeout=15):
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    return cls(host, port, timeout=timeout), (parsed.path or "").rstrip("/")


def _get_json(url, path, scope="health", timeout=2.5):
    conn, base = _conn_for(url, timeout=timeout)
    try:
        conn.request("GET", base + path, headers=headers(scope, {"Accept": "application/json"}))
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status >= 400:
            return None, f"HTTP {resp.status}"
        return json.loads(raw.decode("utf-8", "replace")), None
    except (OSError, http.client.HTTPException, ValueError) as e:
        return None, str(e)
    finally:
        try:
            conn.close()
        except OSError:
            pass


def health(store=None, force=False, url=None):
    """Cached local ingine-serve health, models, and personas. Never auto-starts GPUs; caches failures too."""
    try:
        u = (url or endpoint_url(store)).rstrip("/")
    except ValueError as e:
        return {"ok": False, "url": DEFAULT_URL, "status": "invalid", "error": str(e),
                "models": [], "personas": [], "checked_at": now()}
    t = time.time()
    with _health_lock:
        cached = _health_cache.get(u)
        if not force and cached and t - cached[0] < HEALTH_TTL_S:
            return dict(cached[1])
    doc, err = _get_json(u, "/health", timeout=2.0)
    if not doc:
        res = {
            "ok": False, "url": u, "status": "offline", "error": err or "not connected",
            "model": None, "model_family": None, "kv_cache_mode": None,
            "models": [], "personas": [], "checked_at": now(),
        }
    else:
        mods_doc, _ = _get_json(u, "/v1/models", timeout=2.0)
        pers_doc, _ = _get_json(u, "/v1/personas", timeout=2.0)
        models = []
        for m in (mods_doc or {}).get("data") or []:
            if isinstance(m, dict) and m.get("id"):
                models.append({
                    "id": m["id"],
                    "max_model_len": m.get("max_model_len"),
                    "input_modalities": m.get("input_modalities") or ["text"],
                    "supports_structured_output": bool(m.get("supports_structured_output")),
                })
        personas = []
        raw_p = ((pers_doc or {}).get("data") or (pers_doc or {}).get("personas")) if isinstance(pers_doc, dict) else pers_doc
        for p in raw_p or []:
            if isinstance(p, str):
                personas.append({"id": p, "name": p})
            elif isinstance(p, dict) and (p.get("id") or p.get("name")):
                personas.append({"id": p.get("id") or p.get("name"), "name": p.get("name") or p.get("id"),
                                 "description": p.get("description") or ""})
        res = {
            "ok": True,
            "url": u,
            "status": doc.get("status") or "ok",
            "error": None,
            "model": doc.get("model") or (models[0]["id"] if models else None),
            "model_family": doc.get("model_family"),
            "kv_cache_mode": doc.get("kv_cache_mode"),
            "supported_kv_cache_modes": doc.get("supported_kv_cache_modes") or [],
            "supports_structured_output": bool(doc.get("supports_structured_output")),
            "waiting": doc.get("waiting", 0),
            "running": doc.get("running", 0),
            "active": doc.get("active", 0),
            "max_batch": doc.get("max_batch"),
            "models": models,
            "personas": personas,
            "checked_at": now(),
        }
    with _health_lock:
        _health_cache[u] = (t, res)
    return dict(res)


def clear_health_cache():
    with _health_lock:
        _health_cache.clear()


def _parse_sse_chunk(obj):
    """Extract (delta_text, emerging_dict, items_list, usage_dict, model_name) from one SSE JSON payload."""
    delta_text = ""
    emerging = None
    items = []
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    model = obj.get("model")
    if isinstance(obj.get("emerging"), dict):
        emerging = obj["emerging"]
    elif "item_id" in obj and "step" in obj and "preview" in obj:
        emerging = {k: obj.get(k) for k in ("item_id", "type", "step", "of", "preview") if k in obj}
    if isinstance(obj.get("items"), list):
        items.extend(x for x in obj["items"] if isinstance(x, dict))
    for ch in obj.get("choices") or ():
        if not isinstance(ch, dict):
            continue
        d = ch.get("delta") or ch.get("message") or {}
        if isinstance(d, dict):
            c = d.get("content")
            if isinstance(c, str):
                delta_text += c
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and part.get("type") == "text":
                        delta_text += part.get("text") or ""
                    elif isinstance(part, dict) and part.get("type") in ("image", "video", "voice", "music", "model_3d", "code"):
                        items.append(part)
            if isinstance(d.get("emerging"), dict):
                emerging = d["emerging"]
            if isinstance(d.get("items"), list):
                items.extend(x for x in d["items"] if isinstance(x, dict))
    return delta_text, emerging, items, usage, model


def _parse_sse_reasoning(obj):
    """Extract incremental reasoning/thinking text (delta.reasoning_content / delta.reasoning) from an SSE chunk."""
    out = []
    for ch in obj.get("choices") or ():
        if not isinstance(ch, dict):
            continue
        d = ch.get("delta") or ch.get("message") or {}
        if not isinstance(d, dict):
            continue
        rc = d.get("reasoning_content")
        if rc is None:
            rc = d.get("reasoning")
        if isinstance(rc, str) and rc:
            out.append(rc)
        elif isinstance(rc, list):
            for part in rc:
                if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                    out.append(part["text"])
    return "".join(out)


def stream_chat(url, scope, messages, model=None, persona=None, cancel_event=None,
                on_delta=None, on_reasoning=None, on_emerging=None, on_item=None, timeout=300,
                sterile=False):
    """Stream POST /v1/chat/completions from local ingine-serve. Closes socket promptly when cancel_event is set
    (ingine-serve cancels within 50ms on socket close). Returns {text, reasoning, model, usage, items, elapsed_s, cancelled}."""
    body = {"messages": messages, "stream": True}
    if model:
        body["model"] = model
    if persona and not sterile:
        body["persona"] = persona
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = headers(scope, {
        "Content-Type": "application/json",
        "Content-Length": str(len(payload)),
        "Accept": "text/event-stream",
    })
    t0 = time.monotonic()
    conn, base = _conn_for(url, timeout=timeout)
    full_text = []
    full_reasoning = []
    collected_items = []
    usage = None
    used_model = model
    cancelled = False

    def _watch_cancel():
        if not cancel_event:
            return
        cancel_event.wait()
        try:
            if conn.sock:
                conn.sock.close()
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    watcher = None
    if cancel_event:
        watcher = threading.Thread(target=_watch_cancel, daemon=True)
        watcher.start()

    try:
        conn.request("POST", base + "/v1/chat/completions", body=payload, headers=req_headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            err_txt = resp.read().decode("utf-8", "replace")[:400]
            raise ConnectionError(f"ingine-serve HTTP {resp.status}: {err_txt}")
        ctype = (resp.getheader("Content-Type") or "").lower()
        if "text/event-stream" not in ctype:
            raw = resp.read().decode("utf-8", "replace")
            obj = json.loads(raw) if raw.strip() else {}
            rt = _parse_sse_reasoning(obj)
            if rt:
                full_reasoning.append(rt)
                if on_reasoning:
                    on_reasoning(rt)
            dt, em, its, usg, mod = _parse_sse_chunk(obj)
            if dt:
                full_text.append(dt)
                if on_delta:
                    on_delta(dt)
            if em and on_emerging:
                on_emerging(em)
            for it in its:
                collected_items.append(it)
                if on_item:
                    on_item(it)
            usage = usg or usage
            used_model = mod or used_model
        else:
            while True:
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                line = resp.readline()
                if not line:
                    break
                s = line.decode("utf-8", "replace").strip()
                if not s or s.startswith(":"):  # blank or `: keep-alive` heartbeat
                    continue
                if not s.startswith("data:"):
                    continue
                data = s[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                rt = _parse_sse_reasoning(obj)
                if rt:
                    full_reasoning.append(rt)
                    if on_reasoning:
                        on_reasoning(rt)
                dt, em, its, usg, mod = _parse_sse_chunk(obj)
                if dt:
                    full_text.append(dt)
                    if on_delta:
                        on_delta(dt)
                if em and on_emerging:
                    on_emerging(em)
                for it in its:
                    collected_items.append(it)
                    if on_item:
                        on_item(it)
                if usg:
                    usage = usg
                if mod:
                    used_model = mod
    except (OSError, http.client.HTTPException) as e:
        if cancel_event and cancel_event.is_set():
            cancelled = True
        else:
            raise ConnectionError(f"ingine-serve stream error: {e}") from e
    finally:
        try:
            conn.close()
        except OSError:
            pass

    return {
        "text": "".join(full_text),
        "reasoning": "".join(full_reasoning),
        "model": used_model,
        "usage": usage,
        "items": collected_items,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "cancelled": cancelled,
    }


def transcribe(url, scope, audio_bytes, content_type="audio/webm", filename="voice.webm", timeout=60):
    """POST /v1/audio/transcriptions (Packet C Ears). Returns {ok, text, error, unsupported}."""
    if not audio_bytes:
        raise ValueError("audio payload is empty")
    boundary = "----sb-omni-" + uuid.uuid4().hex
    part = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    conn, base = _conn_for(url, timeout=timeout)
    try:
        conn.request("POST", base + "/v1/audio/transcriptions", body=part, headers=headers(scope, {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(part)),
        }))
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        if resp.status in (404, 405, 501):
            return {"ok": False, "text": "", "unsupported": True, "error": "Voice transcription (Ears) is not enabled on this ingine-serve instance."}
        if resp.status >= 400:
            return {"ok": False, "text": "", "unsupported": False, "error": f"Transcription failed (HTTP {resp.status}): {raw[:200]}"}
        try:
            doc = json.loads(raw)
            txt = (doc.get("text") or "").strip()
        except ValueError:
            txt = raw.strip()
        return {"ok": True, "text": txt, "unsupported": False, "error": None}
    except (OSError, http.client.HTTPException) as e:
        return {"ok": False, "text": "", "unsupported": False, "error": f"ingine-serve unreachable: {e}"}
    finally:
        try:
            conn.close()
        except OSError:
            pass


def call_extension(url, scope, path, payload_dict, timeout=180):
    """Call an optional Atlas Omni media endpoint (/v1/atlas/media/generate, /v1/audio/speech,
    /v1/atlas/audio/compose, /v1/atlas/3d/trellis). Returns {ok, unsupported, content_type, data, json, error}."""
    body = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    conn, base = _conn_for(url, timeout=timeout)
    try:
        conn.request("POST", base + path, body=body, headers=headers(scope, {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }))
        resp = conn.getresponse()
        raw = resp.read()
        ctype = (resp.getheader("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()
        if resp.status in (404, 405, 501):
            return {"ok": False, "unsupported": True, "error": f"Endpoint {path} is not available on this ingine-serve instance."}
        if resp.status >= 400:
            return {"ok": False, "unsupported": False, "error": f"HTTP {resp.status}: {raw.decode('utf-8', 'replace')[:240]}"}
        if "json" in ctype:
            try:
                return {"ok": True, "unsupported": False, "content_type": ctype, "json": json.loads(raw.decode("utf-8", "replace")), "data": None, "error": None}
            except ValueError:
                pass
        return {"ok": True, "unsupported": False, "content_type": ctype, "json": None, "data": raw, "error": None}
    except (OSError, http.client.HTTPException) as e:
        return {"ok": False, "unsupported": False, "error": f"ingine-serve unreachable: {e}"}
    finally:
        try:
            conn.close()
        except OSError:
            pass


# ---------- Media store (~/.local/state/switchboard/media/<project>/<agent>/) ----------
def _safe_slug(s, default="unsorted"):
    clean = "".join(c if c.isalnum() or c in "._-" else "-" for c in (s or "")).strip(".-")
    return clean[:64] or default


def save_media(data, media_type, project="unsorted", agent="omni", name=None, *, uploaded_by=None, scope=None):
    """Persist generated or uploaded multimodal artifact in Switchboard state dir. Returns metadata dict."""
    media_type = (media_type or "application/octet-stream").split(";")[0].strip().lower()
    ext = MEDIA_TYPES.get(media_type, ".bin")
    if not data or len(data) > MAX_MEDIA_BYTES:
        raise ValueError("media payload must be between 1 byte and 200 MB")
    proj = _safe_slug(project, "unsorted")
    scope_slug = _safe_slug(scope if scope is not None else agent, "omni")
    ag = _safe_slug(agent, "omni")
    mid = new_id("med")
    folder = os.path.join(media_root(), proj, ag)
    private_dir(folder)
    path = os.path.join(folder, mid + ext)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    meta = {
        "id": mid,
        "project": proj,
        "agent": ag,
        "scope": scope_slug,
        "uploaded_by": uploaded_by,
        "media_type": media_type,
        "ext": ext,
        "bytes": len(data),
        "name": _safe_slug(name, mid + ext) if name else (mid + ext),
        "path": path,
        "url": f"/api/media/{mid}",
        "created_at": now(),
    }
    idx_dir = os.path.join(media_root(), ".index")
    private_dir(idx_dir)
    idx_path = os.path.join(idx_dir, mid + ".json")
    tmp_path = f"{idx_path}.tmp-{os.getpid()}-{threading.get_ident()}"
    ifd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(ifd, "w", encoding="utf-8") as f:
            json.dump(meta, f, separators=(",", ":"))
            f.flush()
        os.replace(tmp_path, idx_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return meta


def media_meta_checked(mid):
    """Return `(meta_dict, status)` where status is `'ok'`, `'missing'`, or `'corrupt'` (F15b fail-closed)."""
    import stat as _stat
    if not mid or "/" in mid or ".." in mid or "\\" in mid:
        return None, "corrupt"
    p = os.path.join(media_root(), ".index", mid + ".json")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(p, flags)
        try:
            st = os.fstat(fd)
            # F15b: verify regular file AND exact 0600 mode on the opened descriptor (zero pathname TOCTOU).
            if not _stat.S_ISREG(st.st_mode) or _stat.S_IMODE(st.st_mode) != 0o600:
                os.close(fd)
                return None, "corrupt"
            f = os.fdopen(fd, "r", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with f:
            meta = json.load(f)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError):
        return None, "corrupt"
    if not isinstance(meta, dict) or meta.get("id") != mid:
        return None, "corrupt"
    mp = meta.get("path")
    if not isinstance(mp, str) or not mp:
        return None, "corrupt"
    try:
        mst = os.lstat(mp)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "corrupt"
    if not _stat.S_ISREG(mst.st_mode):
        return None, "corrupt"
    return meta, "ok"


def media_meta(mid):
    """Look up stored media item metadata by id, or None."""
    meta, status = media_meta_checked(mid)
    return meta if status == "ok" else None


def adopt_legacy_media(mid, *, uploaded_by="owner", project=None, actor):
    """Explicit owner-only migration helper stamping trusted `uploaded_by` onto a legacy media index (F15b)."""
    if actor != "owner":
        raise PermissionError("only the owner may adopt legacy media attribution")
    if not isinstance(uploaded_by, str) or not uploaded_by.strip():
        raise ValueError("uploaded_by is required")
    meta, status = media_meta_checked(mid)
    if status == "missing":
        raise LookupError(mid)
    if status != "ok":
        raise ValueError(f"media {mid} has unreadable or corrupt metadata index")
    updated = dict(meta)
    updated["uploaded_by"] = uploaded_by.strip()
    if project:
        updated["project"] = _safe_slug(project, updated.get("project") or "unsorted")
    updated["migrated_legacy"] = True
    idx_dir = os.path.join(media_root(), ".index")
    private_dir(idx_dir)
    idx_path = os.path.join(idx_dir, mid + ".json")
    tmp_path = f"{idx_path}.tmp-{os.getpid()}-{threading.get_ident()}"
    ifd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(ifd, "w", encoding="utf-8") as f:
            json.dump(updated, f, separators=(",", ":"))
            f.flush()
        os.replace(tmp_path, idx_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return updated


def save_media_to_project(mid, project_cwd, filename=None, *, hub=None, viewer=None, viewer_verified=False, me=None):
    """Copy a stored media item into <project_cwd>/outputs/omni/<filename>.

    F15b: fails closed when `hub` is omitted; validates trusted `uploaded_by`, panel collar, and project
    authorization AND performs the atomic copy under `collar._COLLAR_LOCK`.
    """
    if hub is None:
        raise PermissionError("save_media_to_project requires hub authorization context")
    if not project_cwd:
        raise ValueError("project working directory does not exist")
    blocked = [os.path.normpath(os.path.expanduser(p.strip()))
               for p in os.environ.get("SB_MEDIA_BLOCKED_PREFIXES", "").split(":") if p.strip()]
    norm_cwd = os.path.normpath(os.path.expanduser(project_cwd))
    if any(norm_cwd == b or norm_cwd.startswith(b + "/") for b in blocked):
        raise PermissionError("refusing to save media inside blocked path")
    if not os.path.isdir(norm_cwd):
        raise ValueError("project working directory does not exist")
    real_cwd = os.path.realpath(norm_cwd)
    if any(real_cwd == b or real_cwd.startswith(b + "/") for b in blocked):
        raise PermissionError("refusing to save media inside blocked path")

    from . import barrier, collar, fieldnotes
    import secrets as _secrets
    with collar._COLLAR_LOCK:
        meta, status = media_meta_checked(mid)
        if status == "missing":
            raise LookupError(mid)
        if status != "ok":
            raise PermissionError("media metadata unreadable or invalid")
        eff_me = me
        if eff_me is None and viewer_verified and viewer and hasattr(hub, "s"):
            cand_me = hub.s.agent(viewer)
            if cand_me and not barrier.unlimited(cand_me["project"]):
                eff_me = cand_me
        elif eff_me is not None and barrier.unlimited(eff_me.get("project")):
            eff_me = None
        if hasattr(hub, "_media_access_error"):
            err = hub._media_access_error(meta, viewer=viewer, viewer_verified=viewer_verified, me=eff_me)
            if err:
                raise PermissionError(err)
        else:
            up = meta.get("uploaded_by")
            caller_is_owner = (viewer is None or viewer == "owner") and not viewer_verified and eff_me is None
            if (not isinstance(up, str) or not up.strip()) and (collar.has_any_active(hub) or not caller_is_owner):
                raise PermissionError("media lacks trusted uploader attribution")
            for cand in (up, meta.get("scope"), meta.get("agent")):
                if cand and cand not in ("owner", "system", "omni"):
                    if collar.is_redacted(hub, cand, viewer, verified=viewer_verified):
                        raise PermissionError("media redacted by panel collar")
        if eff_me is not None:
            allowed_dirs = fieldnotes.explicit_project_dirs(hub, eff_me["project"])
            if not allowed_dirs or not any(real_cwd == d or real_cwd.startswith(d + os.sep) for d in allowed_dirs):
                raise PermissionError("destination directory is outside caller project")
        # F15b: open real_cwd and intermediate outputs/omni via component-wise O_DIRECTORY | O_NOFOLLOW dir_fd
        # so symlinked intermediate directories or root swaps cannot redirect the copy.
        o_dir = getattr(os, "O_DIRECTORY", 0)
        o_nofol = getattr(os, "O_NOFOLLOW", 0)
        root_fd = fieldnotes._open_real_dirfd_nofollow(real_cwd)
        out_fd = None
        try:
            cur_fd = root_fd
            root_fd = None
            for seg in ("outputs", "omni"):
                try:
                    nxt_fd = os.open(seg, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
                except FileNotFoundError:
                    os.mkdir(seg, 0o755, dir_fd=cur_fd)
                    nxt_fd = os.open(seg, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
                except OSError as e:
                    raise PermissionError(f"refusing symlink or invalid output directory {seg!r}: {e}") from e
                os.close(cur_fd)
                cur_fd = nxt_fd
            out_fd = cur_fd
            out_dir = os.path.join(real_cwd, "outputs", "omni")
            base = _safe_slug(filename or meta.get("name") or (mid + meta["ext"]), mid + meta["ext"])
            if not base.endswith(meta["ext"]) and "." not in base:
                base += meta["ext"]
            final_name = base
            try:
                os.lstat(final_name, dir_fd=out_fd)
                stem, ext = os.path.splitext(base)
                final_name = f"{stem}-{mid[-6:]}{ext}"
            except FileNotFoundError:
                pass
            dest = os.path.join(out_dir, final_name)
            import stat as _stat
            flags_r = os.O_RDONLY | o_nofol | getattr(os, "O_NONBLOCK", 0)
            # V8-S2-03: track rfd ownership cleanly so a non-regular payload is never double-closed.
            rfd = os.open(meta["path"], flags_r)
            try:
                rst = os.fstat(rfd)
                if not _stat.S_ISREG(rst.st_mode):
                    raise PermissionError("media payload is not a regular file")
                sf = os.fdopen(rfd, "rb")
                rfd = None
            finally:
                if rfd is not None:
                    os.close(rfd)
            with sf:
                raw_bytes = sf.read()
            tmp_name = f".{final_name}.tmp-{os.getpid()}-{_secrets.token_hex(4)}"
            wfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofol, 0o600, dir_fd=out_fd)
            try:
                try:
                    df = os.fdopen(wfd, "wb")
                except Exception:
                    os.close(wfd)
                    raise
                with df:
                    df.write(raw_bytes)
                    df.flush()
                os.replace(tmp_name, final_name, src_dir_fd=out_fd, dst_dir_fd=out_fd)
            except Exception:
                try:
                    os.unlink(tmp_name, dir_fd=out_fd)
                except OSError:
                    pass
                raise
            return {"id": mid, "saved_to": dest, "bytes": len(raw_bytes)}
        finally:
            for d_fd in (root_fd, out_fd):
                if d_fd is not None:
                    try:
                        os.close(d_fd)
                    except OSError:
                        pass


def encode_image_data_url(path, media_type):
    """Encode a local image file as a data: URL for ingine-serve /v1/chat/completions vision input."""
    raw = open(path, "rb").read()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{media_type};base64,{b64}"


# ---------- Switchboard-owned JSONL transcripts (same reader contract as antigravity.py / hermes.py) ----------
def path_for(sid):
    if not sid:
        return None
    p = os.path.join(ingine_dir(), f"{sid}.jsonl")
    return p if os.path.isfile(p) else None


def ensure_session_path(sid):
    return os.path.join(ingine_dir(), f"{sid}.jsonl")


def append_record(sid, rec):
    """Append one turn/event record to the Switchboard-owned JSONL transcript for sid.

    V8-S2-02: opens with O_NOFOLLOW | O_NONBLOCK and verifies S_ISREG(os.fstat(fd)) so a FIFO or
    symlink at the transcript path fails immediately without blocking `_COLLAR_LOCK`.
    """
    import stat as _stat
    p = ensure_session_path(sid)
    rec = dict(rec)
    rec.setdefault("ts", now())
    line = (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    fd = os.open(p, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise PermissionError("transcript path is not a regular file")
        # Harden file permissions BEFORE writing payload bytes and let any permission failure propagate.
        os.fchmod(fd, 0o600)
        view = memoryview(line)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to transcript")
            written += n
    finally:
        os.close(fd)
    return rec


def entries(line):
    """[(role, text, ts, n_images)] for one JSONL transcript line."""
    try:
        r = json.loads(line)
    except ValueError:
        return []
    if not isinstance(r, dict):
        return []
    role = r.get("role")
    if role not in ("user", "assistant", "tool"):
        return []
    text = (r.get("text") or "").strip()
    items = r.get("items") or []
    if not text and items:
        text = " ".join(f"[{it.get('type', 'item')}: {it.get('caption') or it.get('name') or it.get('media_id') or ''}]"
                        for it in items if isinstance(it, dict))
    n_img = sum(1 for a in (r.get("attachments") or []) if str(a.get("media_type") or "").startswith("image/"))
    return [(role, text[:TEXT_CAP], r.get("ts"), n_img)] if (text or n_img) else []


def _all_lines(path):
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [l.strip() for l in f if l.strip()]
    except OSError:
        return []


def lines_newest_first(path, limit=5000):
    lines = _all_lines(path)
    return list(reversed(lines[-limit:]))


def read_chat(path, limit=40, before=None, after=None):
    """Same shape as transcript.read_chat, preserving rich multimodal items/channel/agent metadata."""
    limit = max(1, min(int(limit), 400))
    before = int(before) if before is not None else None
    after = int(after) if after is not None else None
    rows = []
    for n, raw in enumerate(_all_lines(path), start=1):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("role") not in ("user", "assistant", "tool"):
            continue
        i = n * 8
        if (after is not None and i <= after) or (after is None and before is not None and i >= before):
            continue
        rows.append({
            "id": i,
            "role": r["role"],
            "text": (r.get("text") or "")[:TEXT_CAP],
            "ts": r.get("ts"),
            "n_images": sum(1 for a in (r.get("attachments") or []) if str(a.get("media_type") or "").startswith("image/")),
            "channel": r.get("channel"),
            "agent": r.get("agent"),
            "model": r.get("model"),
            "items": r.get("items") or [],
            "attachments": r.get("attachments") or [],
            "metrics": r.get("metrics"),
            "checkpoint": r.get("checkpoint"),
        })
    if after is not None:
        rows = rows[:2000]
        return {"entries": rows, "before": None, "latest": rows[-1]["id"] if rows else after}
    out = rows[-limit:]
    return {"entries": out, "before": out[0]["id"] if len(rows) > limit and out else None,
            "latest": out[-1]["id"] if out else None}


def last_reply(path):
    for raw in lines_newest_first(path, 200):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if r.get("role") == "assistant" and (r.get("text") or r.get("items")):
            txt = (r.get("text") or "").strip()
            if not txt and r.get("items"):
                txt = "; ".join(f"[{it.get('type')}]" for it in r["items"] if isinstance(it, dict))
            return txt[:TEXT_CAP], r.get("ts")
    return "", None


def last_model(path):
    for raw in lines_newest_first(path, 200):
        try:
            m = json.loads(raw).get("model")
        except (ValueError, AttributeError):
            continue
        if m:
            return m
    return None


def has_user_text(path, needle, since_epoch=0.0):
    if not needle:
        return False
    norm = " ".join(needle.split())[:80]
    for raw in lines_newest_first(path, 200):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if r.get("role") != "user":
            continue
        if since_epoch and r.get("ts") and epoch(r["ts"]) < since_epoch - 5:
            continue
        txt = r.get("text") or ""
        if needle in txt or (norm and norm in " ".join(txt.split())):
            return True
    return False


def usage_stats(path, since_epoch=0.0):
    out = {"context_tokens": None, "context_window": None, "tokens_24h": 0, "last_turn": None}
    for raw in lines_newest_first(path, 1000):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        u = (r.get("metrics") or {}).get("usage") or r.get("usage")
        if not isinstance(u, dict):
            continue
        pt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
        ct = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
        if out["context_tokens"] is None and (pt or ct):
            out["context_tokens"] = pt + ct
            out["last_turn"] = {"input_tokens": pt, "output_tokens": ct, "cache_read": int(u.get("cached_tokens") or 0),
                                "cost_usd": 0.0, "at": r.get("ts")}
        if since_epoch and r.get("ts") and epoch(r["ts"]) < since_epoch:
            if out["context_tokens"] is not None:
                break
            continue
        out["tokens_24h"] += pt + ct
    return out
