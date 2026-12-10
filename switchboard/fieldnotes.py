"""Deterministic, unclamped ethnographic fieldnotes append stream (`ETHNOGRAPHIC_FIELDNOTES.md`).

Atomically appends verbatim, unedited, timestamped, sequentially numbered `## Entry N` blocks to a
project's configured `ETHNOGRAPHIC_FIELDNOTES.md` (default `<project_dir>/ETHNOGRAPHIC_FIELDNOTES.md`)
with zero alteration of prior bytes and zero formal-logic clamping.
"""
import fcntl
import hashlib
import os
import re
import threading
import time

from . import shared

SETTING_PATHS = "fieldnote_paths"
SETTING_SEEN = "fieldnote_seen"
ENTRY_HEAD_RX = re.compile(r"^##\s+Entry\s+(\d+)\b", re.M)
PREFIX_RX = re.compile(r"^\s*(?:\[\s*)?ethn?o?gr(?:ap|pa)h?ic\s+note\b", re.I)
_PATH_LOCKS = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for(path):
    rp = os.path.realpath(path)
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(rp)
        if lk is None:
            lk = _PATH_LOCKS[rp] = threading.Lock()
        return lk


def matches_ethnographic_prefix(text):
    """True when owner input starts with an ethnographic/author/field note prefix (including fast-typed
    transpositions such as 'ethnogrpahic note' or 'ethngrnophic note')."""
    return shared.is_ethnographic_prefix(text)


def configured_paths(store):
    raw = store.setting(SETTING_PATHS, {})
    return dict(raw) if isinstance(raw, dict) else {}


def set_fieldnote_path(store, project, path):
    """Persist per-project ETHNOGRAPHIC_FIELDNOTES.md path override in hub settings."""
    if not project:
        raise ValueError("project is required")
    clean = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not clean:
        raise ValueError("path is required")
    cur = configured_paths(store)
    cur[project] = clean
    store.set_setting(SETTING_PATHS, cur)
    return clean


def project_dir(hub, project):
    """Resolve a project's working directory on disk without creating stray paths."""
    store = hub.s if hasattr(hub, "s") else hub
    p = store.project(project) if hasattr(store, "project") else None
    if p:
        for cand in (p.get("match") or []):
            if isinstance(cand, str) and cand.strip():
                ep = os.path.expanduser(cand.strip())
                if os.path.isdir(ep):
                    return ep
    try:
        rows = store.q("SELECT cwd FROM agents WHERE project=? AND cwd IS NOT NULL AND cwd<>'' ORDER BY gone ASC, id ASC", (project,))
        for r in rows:
            if os.path.isdir(r["cwd"]):
                return r["cwd"]
    except Exception:
        pass
    if hasattr(hub, "ensure_project_dir"):
        try:
            return hub.ensure_project_dir(project)
        except Exception:
            pass
    return os.getcwd()


def fieldnote_path(hub, project):
    """Return (resolved_path, is_configured) for project's ETHNOGRAPHIC_FIELDNOTES.md."""
    store = hub.s if hasattr(hub, "s") else hub
    cfg = configured_paths(store)
    if project in cfg and cfg[project]:
        return os.path.abspath(os.path.expanduser(cfg[project])), True
    return os.path.join(project_dir(hub, project), "ETHNOGRAPHIC_FIELDNOTES.md"), False


def _next_entry_number(prior_text):
    nums = [int(m) for m in ENTRY_HEAD_RX.findall(prior_text or "")]
    return (max(nums) if nums else 0) + 1


def _local_timestamp(ts=None):
    t = time.localtime(time.time() if ts is None else float(ts))
    tz = time.strftime("%Z", t) or "LOCAL"
    return time.strftime(f"%Y-%m-%d %H:%M {tz}", t)


def status(hub, project):
    """Read-only inspection of a project's configured ETHNOGRAPHIC_FIELDNOTES.md."""
    path, is_cfg = fieldnote_path(hub, project)
    exists = os.path.isfile(path)
    size = 0
    last_entry = 0
    if exists:
        try:
            raw = open(path, "rb").read()
            size = len(raw)
            nums = [int(m) for m in ENTRY_HEAD_RX.findall(raw.decode("utf-8", errors="replace"))]
            last_entry = max(nums) if nums else 0
        except OSError:
            pass
    return {
        "project": project,
        "path": path,
        "configured": is_cfg,
        "exists": exists,
        "bytes": size,
        "last_entry": last_entry,
    }


def append_fieldnote(path, text, *, title=None, ts=None):
    """Atomically append a verbatim, unedited, timestamped, sequentially numbered `## Entry N` block.

    Preserves every prior byte identically and applies zero formal-logic clamping or text rewriting.
    Returns `{path, entry, bytes_written, sha256, file_sha256, ts}`.
    """
    if text is None or not str(text).strip():
        raise ValueError("text is required")
    verbatim = str(text)
    full_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(full_path)
    os.makedirs(parent, exist_ok=True)
    lock_path = full_path + ".lock"
    stamp = _local_timestamp(ts)
    heading_suffix = f" ({title.strip()})" if (title and str(title).strip()) else ""

    with _lock_for(full_path):
        lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX)
            prior_bytes = b""
            mode = 0o644
            if os.path.exists(full_path):
                st = os.stat(full_path)
                mode = st.st_mode & 0o777
                with open(full_path, "rb") as f:
                    prior_bytes = f.read()
            prior_text = prior_bytes.decode("utf-8", errors="replace")
            entry_num = _next_entry_number(prior_text)

            prefix = ""
            if prior_bytes:
                if not prior_bytes.endswith(b"\n"):
                    prefix = "\n\n---\n\n"
                elif prior_bytes.endswith(b"\n\n"):
                    prefix = "---\n\n"
                else:
                    prefix = "\n---\n\n"
            body = verbatim if verbatim.endswith("\n") else (verbatim + "\n")
            block = f"{prefix}## Entry {entry_num} — `{stamp}`{heading_suffix}\n\n{body}"
            block_bytes = block.encode("utf-8")
            combined = prior_bytes + block_bytes

            tmp_path = f"{full_path}.sb-tmp-{os.getpid()}-{threading.get_ident()}"
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            try:
                with os.fdopen(fd, "wb") as tf:
                    tf.write(combined)
                    tf.flush()
                    os.fsync(tf.fileno())
                os.replace(tmp_path, full_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        finally:
            try:
                fcntl.flock(lfd, fcntl.LOCK_UN)
            finally:
                os.close(lfd)

    return {
        "path": full_path,
        "entry": entry_num,
        "bytes_written": len(block_bytes),
        "sha256": hashlib.sha256(block_bytes).hexdigest(),
        "file_sha256": hashlib.sha256(combined).hexdigest(),
        "ts": stamp,
    }


def _already_in_tail(path, text, tail_bytes=32768):
    """Avoid duplicating an already-logged entry when scanning historical terminal transcripts."""
    needle = (text or "").strip()
    if not needle or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            tail = f.read().decode("utf-8", errors="replace")
        return needle in tail
    except OSError:
        return False


def maybe_append_from_owner(hub, project, text, *, require_prefix=True, title=None):
    """Prefix hook for owner input: appends verbatim to ETHNOGRAPHIC_FIELDNOTES.md iff prefix matches (deduped)."""
    if not project or not (text or "").strip():
        return None
    if require_prefix and not matches_ethnographic_prefix(text):
        return None
    store = hub.s if hasattr(hub, "s") else hub
    path, _ = fieldnote_path(hub, project)
    key = hashlib.sha256(f"{project}\0{text.strip()}".encode("utf-8")).hexdigest()[:24]
    seen = list(store.setting(SETTING_SEEN, []) or [])
    if key in seen or _already_in_tail(path, text):
        if key not in seen:
            seen = (seen + [key])[-500:]
            store.set_setting(SETTING_SEEN, seen)
        return None
    res = append_fieldnote(path, text, title=title)
    seen = (seen + [key])[-500:]
    store.set_setting(SETTING_SEEN, seen)
    try:
        shared.record_ethnographic_note(store, project, text, frm="owner")
    except Exception:
        pass
    return res
