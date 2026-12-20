"""Deterministic, unclamped ethnographic fieldnotes append stream (`ETHNOGRAPHIC_FIELDNOTES.md`).

Atomically appends verbatim, unedited, timestamped, sequentially numbered `## Entry N` blocks to a
project's configured `ETHNOGRAPHIC_FIELDNOTES.md` (default `<project_dir>/ETHNOGRAPHIC_FIELDNOTES.md`)
with zero alteration of prior bytes and zero formal-logic clamping.
"""
import fcntl
import hashlib
import os
import re
import secrets
import stat
import threading
import time

from . import shared
from .store import now

SETTING_PATHS = "fieldnote_paths"
SETTING_SEEN = "fieldnote_seen"
SETTING_LAST_CAPTURE = "fieldnote_last_capture"
ENTRY_HEAD_RX = re.compile(r"^##\s+Entry\s+(\d+)\b", re.M)
_ENTRY_HEAD_B_RX = re.compile(rb"^##\s+Entry\s+(\d+)\b")
_TIMESTAMPED_ENTRY_HEAD_RX = re.compile(r"^##\s+Entry\s+(\d+)\s+—\s+`\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+[^`]+`")
_APPENDER_MARKER_RX = re.compile(r"<!-- sb-fieldnote-entry:(\d+) chars=(\d+)(?: prev=([0-9a-f]{16}))? -->\r?\n")
_APPENDER_MARKER_B_RX = re.compile(rb"<!-- sb-fieldnote-entry:(\d+) chars=(\d+)(?: prev=([0-9a-f]{16}))? -->\r?\n")
_NEXT_BOUNDARY_RX = re.compile(
    r"(?:\r?\n)*---[ \t]*\r?\n(?:\r?\n)*(?:<!-- sb-fieldnote-entry:\d+ chars=\d+(?: prev=[0-9a-f]{16})? -->\r?\n|##\s+Entry\s+\d+\b)"
)
_NEXT_BOUNDARY_B_RX = re.compile(
    rb"(?:\r?\n)*---[ \t]*\r?\n(?:\r?\n)*(?:<!-- sb-fieldnote-entry:\d+ chars=\d+(?: prev=[0-9a-f]{16})? -->\r?\n|##\s+Entry\s+\d+\b)"
)
_FENCE_RX = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_FENCE_B_RX = re.compile(rb"^[ ]{0,3}(`{3,}|~{3,})")
_TRAILING_SEP_RX = re.compile(r"\r?\n---[ \t]*(?:\r?\n)*$")
PREFIX_RX = re.compile(r"^\s*(?:\[\s*)?ethn?o?gr(?:ap|pa)h?ic\s+note\b", re.I)
_PATH_LOCKS = {}
_PATH_LOCKS_GUARD = threading.Lock()
_SEEN_LOCK = threading.Lock()


def _lock_for(path):
    rp = os.path.realpath(path)
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(rp)
        if lk is None:
            lk = _PATH_LOCKS[rp] = threading.RLock()
        return lk


def matches_ethnographic_prefix(text):
    """True when owner input starts with an ethnographic/author/field note prefix (including fast-typed
    transpositions such as 'ethnogrpahic note' or 'ethngrnophic note')."""
    return shared.is_ethnographic_prefix(text)


def configured_paths(store):
    raw = store.setting(SETTING_PATHS, {})
    return dict(raw) if isinstance(raw, dict) else {}


def explicit_project_dirs(hub, project):
    """Return canonical realpath directories explicitly associated with `project` (match rules or live agents)."""
    store = hub.s if hasattr(hub, "s") else hub
    roots = []
    seen = set()

    def _add(cand):
        if not isinstance(cand, str) or not cand.strip():
            return
        ep = os.path.normpath(os.path.abspath(os.path.expanduser(cand.strip())))
        try:
            st = os.lstat(ep)
        except OSError:
            return
        # F16: reject symlinked roots or symlinked ancestors instead of resolving them with realpath().
        if not stat.S_ISDIR(st.st_mode) or os.path.realpath(ep) != ep:
            return
        if ep not in seen:
            seen.add(ep)
            roots.append(ep)

    p = store.project(project) if hasattr(store, "project") else None
    if p:
        match = p.get("match")
        if isinstance(match, dict):
            cwds = match.get("cwd") or []
            if isinstance(cwds, str):
                cwds = [cwds]
            for cand in cwds:
                _add(cand)
        elif isinstance(match, list):
            for cand in match:
                _add(cand)
    if roots:
        return roots
    try:
        rows = store.q(
            "SELECT cwd FROM agents WHERE project=? AND cwd IS NOT NULL AND cwd<>'' ORDER BY gone ASC, id ASC",
            (project,),
        )
        for r in rows:
            _add(r["cwd"])
    except Exception:
        pass
    return roots


def _check_path_confined(path, allowed_roots):
    """Enforce that path stays inside at least one authorized non-symlinked root directory (F16)."""
    expanded = os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))
    real = os.path.realpath(expanded)
    roots = []
    for r in (allowed_roots or ()):
        if not r:
            continue
        ep = os.path.normpath(os.path.abspath(os.path.expanduser(str(r))))
        try:
            st = os.lstat(ep)
        except OSError:
            continue
        # F16: never call realpath() to follow a symlinked root or symlinked ancestor into an outside directory.
        if not stat.S_ISDIR(st.st_mode) or os.path.realpath(ep) != ep:
            continue
        roots.append(ep)
    if not roots:
        raise PermissionError("no authorized project directory root is configured for fieldnotes")
    for root in sorted(roots, key=len, reverse=True):
        if (expanded == root or expanded.startswith(root + os.sep)) and (
            real == root or real.startswith(root + os.sep)
        ):
            return real
    raise PermissionError(f"fieldnote path {real!r} is outside authorized project directory")


def set_fieldnote_path(store, project, path, *, actor, allowed_root=None):
    """Persist per-project ETHNOGRAPHIC_FIELDNOTES.md path override (explicit owner-only, confined to project dir)."""
    if actor != "owner":
        raise PermissionError("only the owner may change the fieldnotes destination path")
    if not project:
        raise ValueError("project is required")
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("path is required")
    st = store.s if hasattr(store, "s") else store
    clean = os.path.realpath(os.path.expanduser(raw))
    roots = [allowed_root] if allowed_root is not None else explicit_project_dirs(store, project)
    _check_path_confined(clean, roots)
    cur = configured_paths(st)
    cur[project] = clean
    st.set_setting(SETTING_PATHS, cur)
    return clean


def project_dir(hub, project):
    """Resolve a project's working directory on disk without creating stray paths."""
    dirs = explicit_project_dirs(hub, project)
    if dirs:
        return dirs[0]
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


def _is_closing_fence(stripped, fch, flen):
    fm = _FENCE_RX.match(stripped)
    return bool(fm and fm.group(1)[0] == fch and len(fm.group(1)) >= flen and stripped[fm.end():].strip() == "")


def _is_closing_fence_bytes(stripped, fch, flen):
    fm = _FENCE_B_RX.match(stripped)
    return bool(fm and fm.group(1)[:1] == fch and len(fm.group(1)) >= flen and stripped[fm.end():].strip() == b"")


def _open_real_dirfd_nofollow(abs_real_dir):
    """Open canonical `abs_real_dir` by traversing EVERY segment from `/` with `O_DIRECTORY | O_NOFOLLOW` (F16).

    Rejects any symlink along the root or its ancestors and verifies the opened descriptor matches the
    canonical path's expected `(st_dev, st_ino)`. Caller must close the returned fd.
    """
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofol = getattr(os, "O_NOFOLLOW", 0)
    norm = os.path.normpath(str(abs_real_dir))
    if not os.path.isabs(norm):
        raise PermissionError(f"expected absolute canonical directory, got {abs_real_dir!r}")
    try:
        expected_st = os.lstat(norm)
    except OSError as e:
        raise PermissionError(f"authorized directory unavailable ({e})") from e
    if not stat.S_ISDIR(expected_st.st_mode):
        raise PermissionError(f"authorized root {norm!r} is not a real directory")
    cur_fd = os.open(os.sep, os.O_RDONLY | o_dir)
    try:
        for seg in (p for p in norm.split(os.sep) if p):
            if seg in (".", ".."):
                raise PermissionError(f"invalid directory segment {seg!r}")
            try:
                nxt_fd = os.open(seg, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
            except OSError as e:
                raise PermissionError(f"directory component {seg!r} refused ({e})") from e
            os.close(cur_fd)
            cur_fd = nxt_fd
        live_st = os.fstat(cur_fd)
        if not stat.S_ISDIR(live_st.st_mode) or (live_st.st_dev, live_st.st_ino) != (expected_st.st_dev, expected_st.st_ino):
            raise PermissionError("authorized directory changed concurrently during open")
        return cur_fd
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


def _open_confined_dirfd(path, allowed_roots):
    """Open and pin the target file's parent directory fd with `O_DIRECTORY | O_NOFOLLOW` inside `allowed_roots` (F16).

    Walks every path component from `/` through the authorized root and all relative subdirectories via `dir_fd`
    with `O_NOFOLLOW` so concurrent root/ancestor/child directory swaps or symlinks cannot escape the root.
    Returns `(dir_fd, basename, full_real_path)`. Caller must close `dir_fd`.
    """
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofol = getattr(os, "O_NOFOLLOW", 0)
    expanded = os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))
    basename = os.path.basename(expanded)
    if not basename or basename in (".", "..") or os.sep in basename:
        raise PermissionError("invalid fieldnote filename")
    parent_input = os.path.dirname(expanded)
    if allowed_roots is not None:
        # F16: NEVER call os.path.realpath() on an authorized root before opening with O_NOFOLLOW;
        # match against the original normalized roots and walk every segment from `/` with O_NOFOLLOW.
        roots = [
            os.path.normpath(os.path.abspath(os.path.expanduser(str(r))))
            for r in (allowed_roots or ()) if r
        ]
        if not roots:
            raise PermissionError("no authorized project directory root is configured for fieldnotes")
        matched_root = None
        for root in sorted(roots, key=len, reverse=True):
            if expanded == root or expanded.startswith(root + os.sep):
                matched_root = root
                break
        if matched_root is None:
            raise PermissionError(f"fieldnote path {expanded!r} is outside authorized project directory")
        rel_parent = os.path.relpath(parent_input, matched_root)
        parts = [] if rel_parent in ("", ".") else rel_parent.split(os.sep)
        if any(p in ("", ".", "..") for p in parts):
            raise PermissionError("fieldnote path escapes authorized project directory")
        cur_fd = _open_real_dirfd_nofollow(matched_root)
        try:
            for comp in parts:
                try:
                    nxt = os.open(comp, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
                except FileNotFoundError:
                    os.mkdir(comp, 0o755, dir_fd=cur_fd)
                    nxt = os.open(comp, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
                except OSError as e:
                    raise PermissionError(f"fieldnote path component {comp!r} refused ({e})") from e
                os.close(cur_fd)
                cur_fd = nxt
            return cur_fd, basename, os.path.join(matched_root, *parts, basename)
        except BaseException:
            try:
                os.close(cur_fd)
            except OSError:
                pass
            raise
    # Unconfined direct call (allowed_roots is None): still reject symlink target and pin parent dir_fd.
    try:
        st_chk = os.lstat(expanded)
        if stat.S_ISLNK(st_chk.st_mode):
            raise PermissionError("fieldnote target must not be a symlink")
    except FileNotFoundError:
        pass
    os.makedirs(parent_input, exist_ok=True)
    real_parent = os.path.realpath(parent_input)
    dir_fd = _open_real_dirfd_nofollow(real_parent)
    return dir_fd, basename, os.path.join(real_parent, basename)


def _body_has_unmatched_close(body_bytes, fch, flen):
    """True iff `body_bytes` contains an unmatched closing fence for `(fch, flen)` (F17b).

    Handles BOTH labelled (`` ```python ... ``` ``) and unlabelled (`` ``` ... ``` ``) local fenced code blocks
    inside a framed entry body without mistaking a balanced bare opener for an unmatched closing fence.
    """
    lines = [raw_ln.rstrip(b"\r\n") for raw_ln in body_bytes.splitlines()]
    in_local = None
    for idx, stripped in enumerate(lines):
        if in_local is not None:
            lfch, lflen = in_local
            if _is_closing_fence_bytes(stripped, lfch, lflen):
                in_local = None
            continue
        fm = _FENCE_B_RX.match(stripped)
        if not fm:
            continue
        cand_ch = fm.group(1)[:1]
        cand_len = len(fm.group(1))
        rest = stripped[fm.end():]
        if _is_closing_fence_bytes(stripped, fch, flen):
            # A bare fence line matching the outer fence is an opener for a local unlabelled block ONLY if
            # a matching closer exists later in `body_bytes`; otherwise it is an unmatched closing fence.
            if any(_is_closing_fence_bytes(later, cand_ch, cand_len) for later in lines[idx + 1:]):
                in_local = (cand_ch, cand_len)
                continue
            return True
        if not (cand_ch == b"`" and b"`" in rest):
            in_local = (cand_ch, cand_len)
    return False


def _preceded_by_sep(raw, pos):
    """True iff the last non-empty line before byte offset `pos` is an appender `---` separator."""
    if pos <= 0:
        return False
    prev_end = pos
    while prev_end > 0:
        nl = raw.rfind(b"\n", 0, prev_end)
        if nl == -1:
            line = raw[:prev_end].rstrip(b"\r\n").strip()
            return line == b"---"
        line = raw[nl + 1:prev_end].rstrip(b"\r\n").strip()
        if line:
            return line == b"---"
        prev_end = nl
    return False


def _is_verified_framed_tail(raw, pos, fch, flen):
    """True iff `raw[pos:]` is a separator-preceded chain of verified `prev=` framed entries to EOF,
    with no entry swallowing an unmatched closing fence `(fch, flen)` (F17b)."""
    if not _preceded_by_sep(raw, pos):
        return False
    n = len(raw)
    cur = pos
    count = 0
    while cur < n:
        parsed = _try_parse_marked_entry_bytes(raw, cur, require_verified_prev=True, verify_prev=True)
        if parsed is None:
            return False
        _num, m_body, next_pos = parsed
        if _body_has_unmatched_close(m_body.encode("utf-8"), fch, flen):
            return False
        count += 1
        cur = next_pos
        while cur < n:
            nl = raw.find(b"\n", cur)
            line_end = n if nl == -1 else nl + 1
            line_s = raw[cur:line_end].rstrip(b"\r\n").strip()
            if line_s in (b"", b"---"):
                cur = line_end
                continue
            break
    return count > 0


def _has_closing_fence_ahead(raw, pos, fch, flen):
    """True iff a matching closing fence line exists in `raw[pos:]` BEFORE any verified framed appender tail (F17b)."""
    n = len(raw)
    cur = pos
    while cur < n:
        if _is_verified_framed_tail(raw, cur, fch, flen):
            return False
        nl = raw.find(b"\n", cur)
        line_end = n if nl == -1 else nl + 1
        stripped = raw[cur:line_end].rstrip(b"\r\n")
        if _is_closing_fence_bytes(stripped, fch, flen):
            return True
        cur = line_end
    return False


def _utf8_char_end(buf, start, n_chars):
    """Return byte offset after exactly `n_chars` valid UTF-8 codepoints starting at `start`, or None."""
    n = len(buf)
    if start + n_chars > n:
        return None
    cand = buf[start:start + n_chars]
    if cand.isascii():
        return start + n_chars
    pos = start
    count = 0
    while count < n_chars:
        if pos >= n:
            return None
        b0 = buf[pos]
        if b0 < 0x80:
            step = 1
        elif 0xC2 <= b0 <= 0xDF:
            step = 2
        elif 0xE0 <= b0 <= 0xEF:
            step = 3
        elif 0xF0 <= b0 <= 0xF4:
            step = 4
        else:
            return None
        if pos + step > n:
            return None
        pos += step
        count += 1
    try:
        buf[start:pos].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return pos


def _try_parse_marked_entry_bytes(raw, pos, *, require_verified_prev=False, verify_prev=True):
    """Parse a length-framed appender entry from exact raw bytes at byte offset `pos`.

    Verifies `prev=<16hex>` against the exact raw on-disk prefix bytes `raw[:pos]` (F17a) so non-UTF-8
    legacy prefixes hash identically without replacement-character distortion.
    """
    m = _APPENDER_MARKER_B_RX.match(raw, pos)
    if not m:
        return None
    entry_num = int(m.group(1))
    body_chars = int(m.group(2))
    prev_tok = m.group(3).decode("ascii") if m.group(3) else None
    if require_verified_prev:
        if not prev_tok:
            return None
        actual_prev = hashlib.sha256(raw[:pos]).hexdigest()[:16]
        if actual_prev != prev_tok:
            return None
    elif verify_prev and prev_tok:
        actual_prev = hashlib.sha256(raw[:pos]).hexdigest()[:16]
        if actual_prev != prev_tok:
            return None
    h_start = m.end()
    nl = raw.find(b"\n", h_start)
    if nl == -1:
        return None
    heading = raw[h_start:nl].rstrip(b"\r")
    hm = _ENTRY_HEAD_B_RX.match(heading)
    if not hm or int(hm.group(1)) != entry_num:
        return None
    body_start = nl + 1
    if raw[body_start:body_start + 2] == b"\r\n":
        body_start += 2
    elif raw[body_start:body_start + 1] == b"\n":
        body_start += 1
    else:
        return None
    body_end = _utf8_char_end(raw, body_start, body_chars)
    if body_end is None or body_end > len(raw):
        return None
    if body_end != len(raw) and not _NEXT_BOUNDARY_B_RX.match(raw, body_end):
        return None
    return entry_num, raw[body_start:body_end].decode("utf-8"), body_end


def _try_parse_marked_entry(text, pos, *, require_verified_prev=False, verify_prev=True):
    """If `text[pos:]` (str or exact raw bytes) starts a valid length-framed appender entry, return
    `(entry_num, body_text, next_pos)`; otherwise return None."""
    if isinstance(text, (bytes, bytearray)):
        return _try_parse_marked_entry_bytes(
            bytes(text), pos, require_verified_prev=require_verified_prev, verify_prev=verify_prev,
        )
    raw = text.encode("utf-8")
    bpos = len(text[:pos].encode("utf-8"))
    res = _try_parse_marked_entry_bytes(
        raw, bpos, require_verified_prev=require_verified_prev, verify_prev=verify_prev,
    )
    if res is None:
        return None
    entry_num, body_text, next_bpos = res
    next_cpos = len(raw[:next_bpos].decode("utf-8"))
    return entry_num, body_text, next_cpos


def _iter_entries(text, *, verify_prev=True):
    """Yield (entry_num, raw_body) for top-level `## Entry N` blocks (accepts exact `bytes` or `str`).

    Entries written by `append_fieldnote()` carry a length-framed comment header bound to the SHA-256
    of the exact preceding on-disk bytes (`prev=...`, F17a). Inside a CLOSED legacy code fence, fenced
    lines ALWAYS stay literal (zero marker parsing, even with a matching unkeyed prefix hash, F17b);
    only an UNCLOSED legacy fence (no matching closing fence before EOF) recovers at a verified framed
    appender entry.
    """
    if not text:
        return
    raw = bytes(text) if isinstance(text, (bytes, bytearray)) else str(text).encode("utf-8")
    n = len(raw)
    pos = 0
    cur_num = None
    cur_chunks = []
    in_fence = None  # (fence_char_bytes, fence_len, is_closed) for legacy unmarked entries

    while pos < n:
        if in_fence is not None:
            fch, flen, is_closed = in_fence
            # F17b: inside a CLOSED legacy fence, never parse markers (even with matching prefix hash).
            # Only recover from an UNCLOSED legacy fence via a verified raw-byte prefix-hash frame.
            parsed = (
                _try_parse_marked_entry_bytes(raw, pos, require_verified_prev=True, verify_prev=verify_prev)
                if (not is_closed and verify_prev)
                else None
            )
            if parsed is None:
                nl = raw.find(b"\n", pos)
                line_end = n if nl == -1 else nl + 1
                line = raw[pos:line_end]
                pos = line_end
                stripped = line.rstrip(b"\r\n")
                if _is_closing_fence_bytes(stripped, fch, flen):
                    in_fence = None
                if cur_num is not None:
                    cur_chunks.append(line)
                continue
        else:
            parsed = _try_parse_marked_entry_bytes(raw, pos, require_verified_prev=False, verify_prev=verify_prev)

        if parsed is not None:
            if cur_num is not None:
                yield cur_num, b"".join(cur_chunks).decode("utf-8", errors="replace")
                cur_num = None
                cur_chunks = []
            in_fence = None
            m_num, m_body, next_pos = parsed
            yield m_num, m_body
            pos = next_pos
            # Advance past the inter-entry `---` separator (if any) before the next entry
            while pos < n:
                nl = raw.find(b"\n", pos)
                line_end = n if nl == -1 else nl + 1
                line_s = raw[pos:line_end].rstrip(b"\r\n").strip()
                if line_s in (b"", b"---"):
                    pos = line_end
                    continue
                break
            continue

        nl = raw.find(b"\n", pos)
        line_end = n if nl == -1 else nl + 1
        line = raw[pos:line_end]
        pos = line_end
        stripped = line.rstrip(b"\r\n")

        fm = _FENCE_B_RX.match(stripped)
        if fm and not (fm.group(1)[:1] == b"`" and b"`" in stripped[fm.end():]):
            fch, flen = fm.group(1)[:1], len(fm.group(1))
            in_fence = (fch, flen, _has_closing_fence_ahead(raw, pos, fch, flen))
            if cur_num is not None:
                cur_chunks.append(line)
            continue

        hm = _ENTRY_HEAD_B_RX.match(stripped)
        if hm:
            if cur_num is not None:
                yield cur_num, b"".join(cur_chunks).decode("utf-8", errors="replace")
            cur_num = int(hm.group(1))
            cur_chunks = []
        elif cur_num is not None:
            cur_chunks.append(line)

    if cur_num is not None:
        yield cur_num, b"".join(cur_chunks).decode("utf-8", errors="replace")


def _entry_bodies(text, *, verify_prev=True):
    """Return normalized verbatim body strings for all top-level entries in `text` (bytes or str)."""
    entries = list(_iter_entries(text, verify_prev=verify_prev))
    bodies = []
    for idx, (_num, raw_body) in enumerate(entries):
        body = _TRAILING_SEP_RX.sub("", raw_body) if idx < len(entries) - 1 else raw_body
        bodies.append(body.strip())
    return bodies


def _has_entry_body(text, needle, *, verify_prev=True):
    want = (needle or "").strip()
    if not want or not text:
        return False
    return any(body == want for body in _entry_bodies(text, verify_prev=verify_prev))


def _next_entry_number(prior_data):
    nums = [num for num, _ in _iter_entries(prior_data)]
    return (max(nums) if nums else 0) + 1


def _local_timestamp(ts=None):
    t = time.localtime(time.time() if ts is None else float(ts))
    tz = time.strftime("%Z", t) or "LOCAL"
    return time.strftime(f"%Y-%m-%d %H:%M {tz}", t)


def last_capture(store, project=None):
    """Return metadata for the most recent ethnographic auto-capture (metadata only; never includes note text)."""
    raw = store.setting(SETTING_LAST_CAPTURE)
    if not isinstance(raw, dict) or not raw.get("entry"):
        return None
    if project and raw.get("project") != project:
        return None
    return dict(raw)


def status(hub, project):
    """Read-only inspection of a project's configured ETHNOGRAPHIC_FIELDNOTES.md."""
    store = hub.s if hasattr(hub, "s") else hub
    path, is_cfg = fieldnote_path(hub, project)
    exists = os.path.isfile(path)
    size = 0
    last_entry = 0
    if exists:
        try:
            with open(path, "rb") as f:
                raw = f.read()
            size = len(raw)
            nums = [num for num, _ in _iter_entries(raw)]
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
        "last_auto_capture": last_capture(store, project=project),
    }


def append_fieldnote(path, text, *, title=None, ts=None, dedupe=False, allowed_roots=None):
    """Atomically append a verbatim, unedited, timestamped, sequentially numbered `## Entry N` block.

    Preserves every prior byte identically and applies zero formal-logic clamping or text rewriting.
    Rejects multiline titles (F17) and re-verifies project-directory confinement when `allowed_roots` is given (F16).
    When `dedupe=True`, skips appending and returns None if an existing entry already has the exact same body.
    Returns `{path, entry, bytes_written, sha256, file_sha256, ts}` (or None when deduped).
    """
    if text is None or not str(text).strip():
        raise ValueError("text is required")
    clean_title = ""
    if title is not None:
        raw_title = str(title)
        if "\n" in raw_title or "\r" in raw_title:
            raise ValueError("title must be a single line (newlines are not allowed)")
        clean_title = raw_title.strip()
    verbatim = str(text)
    stamp = _local_timestamp(ts)
    heading_suffix = f" ({clean_title})" if clean_title else ""
    o_nofol = getattr(os, "O_NOFOLLOW", 0)

    # F16: pin the target's parent directory via O_DIRECTORY | O_NOFOLLOW before locking or touching files.
    dir_fd, basename, full_path = _open_confined_dirfd(path, allowed_roots)
    lock_name = basename + ".lock"
    try:
        with _lock_for(full_path):
            lfd = os.open(lock_name, os.O_CREAT | os.O_RDWR | o_nofol, 0o600, dir_fd=dir_fd)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                prior_bytes = b""
                mode = 0o644
                try:
                    rfd = os.open(basename, os.O_RDONLY | o_nofol, dir_fd=dir_fd)
                except FileNotFoundError:
                    rfd = None
                except OSError as e:
                    raise PermissionError(f"fieldnote target {basename!r} refused ({e})") from e
                if rfd is not None:
                    try:
                        st = os.fstat(rfd)
                        if not stat.S_ISREG(st.st_mode):
                            raise PermissionError("fieldnote target must be a regular file")
                        mode = st.st_mode & 0o777
                        rf = os.fdopen(rfd, "rb")
                    except BaseException:
                        os.close(rfd)
                        raise
                    with rf:
                        prior_bytes = rf.read()
                if dedupe and _has_entry_body(prior_bytes, verbatim):
                    return None
                entry_num = _next_entry_number(prior_bytes)

                prefix = ""
                if prior_bytes:
                    if not prior_bytes.endswith(b"\n"):
                        prefix = "\n\n---\n\n"
                    elif prior_bytes.endswith(b"\n\n"):
                        prefix = "---\n\n"
                    else:
                        prefix = "\n---\n\n"
                body = verbatim if verbatim.endswith("\n") else (verbatim + "\n")
                # F17a: hash exact raw on-disk prefix bytes + separator bytes (never decoded/re-encoded text).
                prev_hash = hashlib.sha256(prior_bytes + prefix.encode("utf-8")).hexdigest()[:16]
                marker = f"<!-- sb-fieldnote-entry:{entry_num} chars={len(body)} prev={prev_hash} -->\n"
                block = f"{prefix}{marker}## Entry {entry_num} — `{stamp}`{heading_suffix}\n\n{body}"
                block_bytes = block.encode("utf-8")
                combined = prior_bytes + block_bytes

                tmp_name = f".{basename}.sb-tmp-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(4)}"
                fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofol, mode, dir_fd=dir_fd)
                try:
                    with os.fdopen(fd, "wb") as tf:
                        tf.write(combined)
                        tf.flush()
                        os.fsync(tf.fileno())
                    os.replace(tmp_name, basename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except Exception:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    raise
            finally:
                try:
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                finally:
                    os.close(lfd)
    finally:
        os.close(dir_fd)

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
        read_bytes = max(tail_bytes, len(needle.encode("utf-8")) + 4096)
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - read_bytes))
            tail = f.read()
        return _has_entry_body(tail, needle, verify_prev=(size <= read_bytes))
    except OSError:
        return False


def _seen_has(store, key):
    with _SEEN_LOCK:
        seen = store.setting(SETTING_SEEN, []) or []
        return key in seen


def _seen_add(store, key):
    with _SEEN_LOCK:
        seen = list(store.setting(SETTING_SEEN, []) or [])
        if key not in seen:
            seen = (seen + [key])[-500:]
            store.set_setting(SETTING_SEEN, seen)


def _find_recent_ethnographic_note_id(store, project, text):
    clean = (text or "").strip()
    if not clean or not project:
        return None
    try:
        rows = store.q(
            "SELECT id, text FROM notes WHERE project=? AND kind='ethnographic' ORDER BY id DESC LIMIT 10",
            (project,),
        )
        for r in rows:
            if (r.get("text") or "").strip() == clean:
                return int(r["id"])
    except Exception:
        pass
    return None


def maybe_append_from_owner(hub, project, text, *, require_prefix=True, title=None, agent_id=None):
    """Prefix hook for owner input: appends verbatim to ETHNOGRAPHIC_FIELDNOTES.md iff prefix matches (deduped)."""
    if not project or not (text or "").strip():
        return None
    if require_prefix and not matches_ethnographic_prefix(text):
        return None
    store = hub.s if hasattr(hub, "s") else hub
    path, _ = fieldnote_path(hub, project)
    roots = explicit_project_dirs(hub, project)
    key = hashlib.sha256(f"{project}\0{text.strip()}".encode("utf-8")).hexdigest()[:24]
    with _lock_for(path):
        if _seen_has(store, key):
            return None
        res = append_fieldnote(path, text, title=title, dedupe=True, allowed_roots=roots)
        _seen_add(store, key)
        if res is None:
            return None
    note_id = None
    try:
        note_id = shared.record_ethnographic_note(store, project, text, frm="owner")
        if note_id is None:
            note_id = _find_recent_ethnographic_note_id(store, project, text)
    except Exception:
        pass
    cap = {
        "id": res["sha256"][:12],
        "project": project,
        "agent": agent_id,
        "entry": res["entry"],
        "note_id": note_id,
        "file": os.path.basename(res["path"]),
        "ts": now(),
    }
    try:
        store.set_setting(SETTING_LAST_CAPTURE, cap)
    except Exception:
        pass
    try:
        ev_msg = (
            f"ethnographic auto-captured -> Entry {res['entry']}"
            + (f" (n{note_id})" if note_id else "")
            + f" [{cap['file']}]"
        )
        store.event(agent_id, "fieldnote", ev_msg)
    except Exception:
        pass
    res["note_id"] = note_id
    res["capture"] = cap
    return res
