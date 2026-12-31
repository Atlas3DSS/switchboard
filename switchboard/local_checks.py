"""Opt-in zero-LLM recurring local devbox CPU named checks (`sb_local_checks_v1`).

Strictly DEFAULT OFF everywhere, zero generic shell hooks, zero remote/paid execution,
zero owner pings or LLM wakeups in quiet mode (default), and zero changes to `blind_review_v1`.

Key invariants:
- Closed named check registry: `kind="pinned_python_verifier"` only (lead/owner registration).
- Regular-file-only target strictly inside canonical project root (rejects symlinks & traversal),
  with mandatory 64-hex `entry_sha256` re-verified fail-closed before enqueue AND again at execve.
- Isolated execve via `local_check_exec.py`: `python3 -IB <script>` (zero extra args, shell=False,
  stripped env, empty HOME/TMPDIR, optional `unshare -rn` net isolation, hard stdin/stdout/stderr caps).
- Canonical `project_queue` execution strictly on `pool="devbox_cpu"`, `host="devbox"`, `gpu_mib=None`,
  low priority (`80..99`, default `90`), bounded resources (`threads<=4`, `mem_mib<=4096`, `wall<=900s`).
- Deterministic dedup compares `(check_version, entry_sha256, input_hash)` ONLY against the LAST
  completed run (so `A -> B -> A` transitions re-run and stay visible); failed/skipped_halt/timeout
  runs NEVER mark completed; single-flight guard blocks concurrent duplicates.
- Auto-excludes `.git`, `__pycache__`, `*.pyc`, `.sb_local_checks`, `/mnt/storage/Box`, symlinks,
  and declared `exclude_globs` (never hashes check outputs).
"""
import fnmatch
import hashlib
import json
import os
import re
import stat
import sys
import time

from . import barrier, hosts, jobs, local_check_exec, nodes, queues, schedules
from .store import STATE, epoch, iso_from_epoch, new_id, now, private_dir

SCHEMA_VERSION = "sb_local_checks_v1"
ALLOWED_KINDS = frozenset({"pinned_python_verifier"})
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")

MAX_ALLOWLIST_ENTRIES = 64
MAX_EXCLUDE_ENTRIES = 64
MAX_INPUT_FILES = 256
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 64 * 1024 * 1024
MAX_GLOB_DEPTH = 4
MAX_RETAINED_RUNS = 200
ORPHAN_SCRATCH_TTL_S = 24 * 3600

MIN_THREADS, MAX_THREADS, DEFAULT_THREADS = 1, 4, 1
MIN_MEM_MIB, MAX_MEM_MIB, DEFAULT_MEM_MIB = 128, 4096, 1024
MIN_WALL_S, MAX_WALL_S, DEFAULT_WALL_S = 10, 900, 120
MIN_PRIORITY, MAX_PRIORITY, DEFAULT_PRIORITY = 80, 99, 90

BUILTIN_EXCLUDES = (".git", ".git/**", "__pycache__", "__pycache__/**", "*.pyc", ".sb_local_checks", ".sb_local_checks/**")
FORBIDDEN_PREFIXES = ("/mnt/storage/Box",)
IN_FLIGHT_STATUSES = frozenset({"queued", "running"})

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "default_enabled": False,
    "allowed_kinds": sorted(ALLOWED_KINDS),
    "lead_or_owner_pin_only": True,
    "no_generic_shell": True,
    "no_symlinks_or_traversal": True,
    "pin_verified_pre_enqueue_and_execve": True,
    "pool": "devbox_cpu",
    "host": "devbox",
    "gpu_allowed": False,
    "remote_or_paid_hosts_allowed": False,
    "priority_range": [MIN_PRIORITY, MAX_PRIORITY],
    "threads_range": [MIN_THREADS, MAX_THREADS],
    "mem_mib_range": [MIN_MEM_MIB, MAX_MEM_MIB],
    "max_wall_s_range": [MIN_WALL_S, MAX_WALL_S],
    "stdin_cap_bytes": local_check_exec.MAX_STDIN_BYTES,
    "stdout_cap_bytes": local_check_exec.MAX_STDOUT_BYTES,
    "stderr_cap_bytes": local_check_exec.MAX_STDERR_BYTES,
    "compact_result_cap_bytes": local_check_exec.MAX_COMPACT_RESULT_BYTES,
    "max_input_files": MAX_INPUT_FILES,
    "max_file_bytes": MAX_FILE_BYTES,
    "max_total_input_bytes": MAX_TOTAL_INPUT_BYTES,
    "dedup_compares_last_completed_only": True,
    "single_flight_enforced": True,
    "quiet_default": True,
    "zero_owner_pings_in_quiet": True,
    "zero_llm_wakeups_in_quiet": True,
    "cross_project_data": False,
    "modifies_blind_review": False,
    "retained_runs_per_check": MAX_RETAINED_RUNS,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_check_specs (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'pinned_python_verifier',
  enabled INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0,
  check_version TEXT NOT NULL,
  script_relpath TEXT NOT NULL,
  entry_sha256 TEXT NOT NULL,
  project_root TEXT NOT NULL,
  input_allowlist_json TEXT NOT NULL DEFAULT '[]',
  exclude_globs_json TEXT NOT NULL DEFAULT '[]',
  spec TEXT NOT NULL,
  tz TEXT NOT NULL DEFAULT 'local',
  threads INTEGER NOT NULL DEFAULT 1,
  mem_mib INTEGER NOT NULL DEFAULT 1024,
  max_wall_s INTEGER NOT NULL DEFAULT 120,
  priority INTEGER NOT NULL DEFAULT 90,
  quiet INTEGER NOT NULL DEFAULT 1,
  next_run_at TEXT,
  last_run_at TEXT,
  last_status TEXT NOT NULL DEFAULT '',
  last_completed_run_id TEXT,
  last_completed_composite_hash TEXT,
  last_completed_result_hash TEXT,
  last_completed_at TEXT,
  registered_by TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, name)
);
CREATE INDEX IF NOT EXISTS local_check_specs_due ON local_check_specs(enabled, paused, next_run_at);

CREATE TABLE IF NOT EXISTS local_check_runs (
  id TEXT PRIMARY KEY,
  check_id TEXT NOT NULL,
  project TEXT NOT NULL,
  check_name TEXT NOT NULL,
  slot TEXT NOT NULL,
  status TEXT NOT NULL,
  check_version TEXT NOT NULL DEFAULT '',
  entry_sha256 TEXT NOT NULL DEFAULT '',
  input_hash TEXT NOT NULL DEFAULT '',
  composite_hash TEXT NOT NULL DEFAULT '',
  file_count INTEGER NOT NULL DEFAULT 0,
  total_input_bytes INTEGER NOT NULL DEFAULT 0,
  queue_item_id INTEGER,
  job_id TEXT,
  exit_code INTEGER,
  result_status TEXT NOT NULL DEFAULT '',
  result_summary TEXT NOT NULL DEFAULT '',
  result_hash TEXT,
  prior_result_hash TEXT,
  result_changed INTEGER NOT NULL DEFAULT 0,
  result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  net_isolated INTEGER NOT NULL DEFAULT 0,
  started_at TEXT,
  finished_at TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(check_id, slot)
);
CREATE INDEX IF NOT EXISTS local_check_runs_check ON local_check_runs(check_id, created_at DESC);
CREATE INDEX IF NOT EXISTS local_check_runs_proj ON local_check_runs(project, check_name, created_at DESC);
CREATE INDEX IF NOT EXISTS local_check_runs_inflight ON local_check_runs(status, check_id);
"""


class InputBoundsError(ValueError):
    """Raised when an input allowlist scan exceeds hard file count or byte caps."""


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_str(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _jloads(raw, default):
    if isinstance(raw, type(default)):
        return raw
    try:
        v = json.loads(raw or "")
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _strict_opt_bool(v, name):
    if v is None:
        return None
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be a strict JSON boolean (true/false)")
    return v


def ensure_schema(store):
    """Idempotently create `sb_local_checks_v1` SQLite tables (and ensure `project_queue` exists)."""
    queues.init(store)
    with store.lock:
        store.db.executescript(SCHEMA)


def _scratch_dir(store):
    base = getattr(store, "state_dir", None) or os.path.expanduser(os.environ.get("SB_STATE", STATE))
    d = os.path.join(base, "local_checks", "runs")
    private_dir(d)
    return d


def _is_halted(hub):
    try:
        if hosts.halt_state(hub):
            return True
    except Exception:
        pass
    try:
        if os.path.exists(os.path.join(hub.s.state_dir, "HALT")):
            return True
    except Exception:
        pass
    return False


def _require_lead_or_owner(hub, project, actor):
    """Enforce Option (B): only project lead or owner/maintainer may register, pin, or mutate local checks."""
    if not actor or actor in ("owner", "system"):
        return
    ag = hub.s.agent(actor)
    if not ag:
        raise PermissionError(f"unknown actor {actor!r} cannot register/modify local checks")
    if barrier.unlimited(ag.get("project")):
        return
    if (ag.get("project") or "") != project:
        raise PermissionError(f"actor {actor!r} cannot modify local checks in project {project!r}")
    p = hub.s.project(project) or {}
    if p.get("lead") == actor:
        return
    st = nodes.seats(hub, project)
    for seat in st.get("seats") or []:
        if seat.get("role") == "lead" and seat.get("agent") == actor:
            return
    raise PermissionError(f"only the lead of project {project!r} or owner may register/modify local checks")


def resolve_project_roots(store, project):
    """Return ordered list of canonical allowed project roots (never '/' or bare $HOME)."""
    home = os.path.realpath(os.path.expanduser("~"))
    cands = []
    p = store.project(project) or {}
    match = _jloads(p.get("match"), {})
    for d in (match.get("cwd") or ()):
        if d:
            cands.append(str(d))
    sources = _jloads(p.get("sources"), [])
    for src in sources:
        if isinstance(src, dict) and src.get("kind") == "git" and src.get("path"):
            cands.append(str(src["path"]))
    lead_id = p.get("lead")
    if lead_id:
        ag = store.agent(lead_id)
        if ag and ag.get("cwd"):
            cands.append(str(ag["cwd"]))
    for ag in store.q("SELECT cwd FROM agents WHERE project=? AND gone=0 AND cwd IS NOT NULL AND cwd<>'' ORDER BY created_at ASC", (project,)):
        cands.append(str(ag["cwd"]))

    roots = []
    for raw in cands:
        rp = os.path.realpath(os.path.expanduser(raw))
        if not rp or rp in ("/", home) or any(rp.startswith(fp) for fp in FORBIDDEN_PREFIXES):
            continue
        if os.path.isdir(rp) and rp not in roots:
            roots.append(rp)
    return roots


def _pick_project_root(store, project, requested_root=None):
    roots = resolve_project_roots(store, project)
    if not roots:
        raise ValueError(f"project {project!r} has no configured canonical project root directory")
    if requested_root:
        req_real = os.path.realpath(os.path.expanduser(str(requested_root).strip()))
        for r in roots:
            if req_real == r or req_real.startswith(r + os.sep):
                if os.path.isdir(req_real):
                    return req_real
        raise ValueError(f"project_root {requested_root!r} is outside allowed roots for project {project!r}")
    return roots[0]


def verify_pinned_script(project_root, script_relpath, expected_sha256):
    """Fail-closed check: regular file inside `project_root`, zero symlinks/traversal, exact `entry_sha256`."""
    if not SHA256_RE.fullmatch(str(expected_sha256 or "").strip().lower()):
        return None, "entry_sha256_must_be_64_lowercase_hex"
    return local_check_exec._verify_pinned_script(project_root, script_relpath, expected_sha256.strip().lower())


# ---------- Bounded Allowlist Input Scanner & Hashing ----------

def _clean_rel_pattern(pat, label):
    if not isinstance(pat, str):
        raise ValueError(f"{label} entries must be strings")
    p = pat.strip()
    if not p or "\x00" in p or "\\" in p or p.startswith("/"):
        raise ValueError(f"invalid {label} pattern {pat!r}: must be project-relative POSIX path/glob")
    parts = p.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        raise ValueError(f"invalid {label} pattern {pat!r}: traversal or empty segment rejected")
    if len(parts) > MAX_GLOB_DEPTH + 3:
        raise ValueError(f"invalid {label} pattern {pat!r}: exceeds max depth")
    return p


def _matches_any_glob(rel, globs):
    parts = rel.split("/")
    for g in globs:
        if fnmatch.fnmatch(rel, g):
            return True
        if g.endswith("/**"):
            pref = g[:-3]
            if rel == pref or rel.startswith(pref + "/"):
                return True
        if "/" not in g and any(fnmatch.fnmatch(seg, g) for seg in parts):
            return True
    return False


def _is_glob(pat):
    return any(ch in pat for ch in ("*", "?", "["))


def _expand_allowlist_entry(root_real, pat, all_excludes):
    """Expand one allowlist entry strictly inside `root_real` without following symlinks."""
    if not _is_glob(pat):
        if _matches_any_glob(pat, all_excludes):
            return []
        cur = root_real
        for seg in pat.split("/"):
            cur = os.path.join(cur, seg)
            if os.path.islink(cur):
                raise ValueError(f"allowlist path {pat!r} contains a symlink (rejected)")
        try:
            st = os.lstat(cur)
        except OSError:
            return [(pat, None)]  # explicit missing allowlist file -> tracked so creation/removal flips hash!
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"allowlist exact path {pat!r} is not a regular file")
        real_cur = os.path.realpath(cur)
        if not real_cur.startswith(root_real + os.sep) or any(real_cur.startswith(fp) for fp in FORBIDDEN_PREFIXES):
            raise ValueError(f"allowlist path {pat!r} escapes project root or hits forbidden mount")
        return [(pat, cur)]

    # Bounded glob: walk from longest non-glob directory prefix strictly without following symlinks!
    parts = pat.split("/")
    prefix_parts = []
    for seg in parts:
        if _is_glob(seg):
            break
        prefix_parts.append(seg)
    if not prefix_parts:
        raise ValueError(f"glob pattern {pat!r} must start with a project subdirectory prefix (no root-level wildcard)")
    base_dir = root_real
    for seg in prefix_parts:
        base_dir = os.path.join(base_dir, seg)
        if os.path.islink(base_dir):
            return []
    if not os.path.isdir(base_dir):
        return []
    base_depth = len(prefix_parts)
    recursive = "**" in parts
    found = []
    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root_real).replace(os.sep, "/")
        cur_depth = 0 if rel_dir == "." else len(rel_dir.split("/"))
        # Prune symlinks, excluded dirs, and depth limit!
        keep_dirs = []
        for dn in sorted(dirnames):
            full_d = os.path.join(dirpath, dn)
            rel_d = f"{rel_dir}/{dn}" if rel_dir != "." else dn
            if os.path.islink(full_d) or _matches_any_glob(rel_d, all_excludes):
                continue
            if recursive and (cur_depth - base_depth) < MAX_GLOB_DEPTH:
                keep_dirs.append(dn)
        dirnames[:] = keep_dirs
        for fn in sorted(filenames):
            rel_f = f"{rel_dir}/{fn}" if rel_dir != "." else fn
            full_f = os.path.join(dirpath, fn)
            if os.path.islink(full_f) or _matches_any_glob(rel_f, all_excludes):
                continue
            if _glob_match_posix(rel_f, pat):
                try:
                    st = os.lstat(full_f)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    real_f = os.path.realpath(full_f)
                    if real_f.startswith(root_real + os.sep) and not any(real_f.startswith(fp) for fp in FORBIDDEN_PREFIXES):
                        found.append((rel_f, full_f))
        if not recursive:
            dirnames[:] = []
    return found


def _glob_match_posix(rel, pat):
    """Pure-stdlib POSIX path glob supporting single-segment `*`/`?` and recursive `**`."""
    r_parts = rel.split("/")
    p_parts = pat.split("/")

    def _rec(ri, pi):
        if pi == len(p_parts):
            return ri == len(r_parts)
        if p_parts[pi] == "**":
            if _rec(ri, pi + 1):
                return True
            if ri < len(r_parts):
                return _rec(ri + 1, pi)
            return False
        if ri == len(r_parts):
            return False
        if fnmatch.fnmatchcase(r_parts[ri], p_parts[pi]):
            return _rec(ri + 1, pi + 1)
        return False

    return _rec(0, 0)


def scan_inputs(project_root, allowlist, excludes=()):
    """Deterministically enumerate & hash bounded allowlist files; excludes symlinks & own outputs."""
    root_real = os.path.realpath(project_root)
    clean_allow = sorted({_clean_rel_pattern(p, "input_allowlist") for p in (allowlist or ())})
    clean_excl = sorted({_clean_rel_pattern(p, "exclude_globs") for p in (excludes or ())})
    all_excl = tuple(BUILTIN_EXCLUDES) + tuple(clean_excl)

    seen = {}
    for pat in clean_allow:
        for rel, full in _expand_allowlist_entry(root_real, pat, all_excl):
            # Present file wins over missing placeholder if both matched
            if rel not in seen or (seen[rel] is None and full is not None):
                seen[rel] = full
            if len(seen) > MAX_INPUT_FILES:
                raise InputBoundsError(f"matched input files exceed cap ({MAX_INPUT_FILES})")

    files = []
    total_bytes = 0
    for rel in sorted(seen.keys()):
        full = seen[rel]
        if full is None:
            files.append({"path": rel, "status": "missing", "sha256": None, "size": 0})
            continue
        st = os.lstat(full)
        if st.st_size > MAX_FILE_BYTES:
            raise InputBoundsError(f"input file {rel!r} exceeds single-file cap ({st.st_size}>{MAX_FILE_BYTES})")
        total_bytes += st.st_size
        if total_bytes > MAX_TOTAL_INPUT_BYTES:
            raise InputBoundsError(f"total input bytes exceed cap ({total_bytes}>{MAX_TOTAL_INPUT_BYTES})")
        h = hashlib.sha256()
        with open(full, "rb") as f:
            while True:
                blk = f.read(65536)
                if not blk:
                    break
                h.update(blk)
        files.append({"path": rel, "status": "present", "sha256": h.hexdigest(), "size": int(st.st_size)})

    input_hash = _sha256_str(_canon({
        "allowlist": clean_allow,
        "excludes": clean_excl,
        "files": files,
    }))
    return {
        "files": files,
        "file_count": len(files),
        "total_input_bytes": total_bytes,
        "input_hash": input_hash,
    }


def compute_composite_hash(check_version, entry_sha256, input_hash):
    """Composite dedup key binding code pin + policy/spec version + full input hash."""
    return _sha256_str(_canon({
        "schema": SCHEMA_VERSION,
        "check_version": str(check_version),
        "entry_sha256": str(entry_sha256).lower(),
        "input_hash": str(input_hash).lower(),
    }))


# ---------- Registration & Spec Management ----------

def _spec_view(row):
    return {
        "id": row["id"],
        "project": row["project"],
        "name": row["name"],
        "kind": row["kind"],
        "enabled": bool(row["enabled"]),
        "paused": bool(row["paused"]),
        "check_version": row["check_version"],
        "script_relpath": row["script_relpath"],
        "entry_sha256": row["entry_sha256"],
        "project_root": row["project_root"],
        "input_allowlist": _jloads(row["input_allowlist_json"], []),
        "exclude_globs": _jloads(row["exclude_globs_json"], []),
        "spec": row["spec"],
        "tz": row["tz"],
        "pool": "devbox_cpu",
        "host": "devbox",
        "threads": int(row["threads"]),
        "mem_mib": int(row["mem_mib"]),
        "max_wall_s": int(row["max_wall_s"]),
        "priority": int(row["priority"]),
        "quiet": bool(row["quiet"]),
        "next_run_at": row["next_run_at"],
        "last_run_at": row["last_run_at"],
        "last_status": row["last_status"] or "",
        "last_completed_run_id": row["last_completed_run_id"],
        "last_completed_composite_hash": row["last_completed_composite_hash"],
        "last_completed_result_hash": row["last_completed_result_hash"],
        "last_completed_at": row["last_completed_at"],
        "registered_by": row["registered_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _run_view(row):
    return {
        "id": row["id"],
        "check_id": row["check_id"],
        "project": row["project"],
        "check_name": row["check_name"],
        "slot": row["slot"],
        "status": row["status"],
        "check_version": row["check_version"],
        "entry_sha256": row["entry_sha256"],
        "input_hash": row["input_hash"],
        "composite_hash": row["composite_hash"],
        "file_count": int(row["file_count"] or 0),
        "total_input_bytes": int(row["total_input_bytes"] or 0),
        "queue_item_id": row["queue_item_id"],
        "job_id": row["job_id"],
        "exit_code": row["exit_code"],
        "result_status": row["result_status"] or "",
        "result_summary": row["result_summary"] or "",
        "result_hash": row["result_hash"],
        "prior_result_hash": row["prior_result_hash"],
        "result_changed": bool(row["result_changed"]),
        "result": _jloads(row["result_json"], {}),
        "error": row["error"] or "",
        "net_isolated": bool(row["net_isolated"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "created_at": row["created_at"],
    }


def register_check(hub, project, body, *, actor="owner"):
    """Lead/owner-only registration or update of a pinned local check (strictly default OFF unless enabled=true)."""
    ensure_schema(hub.s)
    _require_lead_or_owner(hub, project, actor)
    if not isinstance(body, dict):
        raise ValueError("register body must be a JSON object")

    name = str(body.get("name") or "").strip()
    if not NAME_RE.fullmatch(name):
        raise ValueError("name must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    kind = str(body.get("kind") or "pinned_python_verifier").strip().lower()
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"kind must be one of {sorted(ALLOWED_KINDS)} (generic shell hooks are forbidden)")
    check_version = str(body.get("check_version") or "v1").strip()
    if not VERSION_RE.fullmatch(check_version):
        raise ValueError("check_version must match ^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")

    # Enforce immutable local-only execution pool/host!
    if body.get("pool") not in (None, "", "devbox_cpu"):
        raise ValueError("pool is immutable and must be 'devbox_cpu'")
    if body.get("host") not in (None, "", "devbox"):
        raise ValueError("host is immutable and must be 'devbox'")
    if body.get("gpu_mib") not in (None, 0, "0"):
        raise ValueError("GPU allocation is forbidden for local checks")

    project_root = _pick_project_root(hub.s, project, body.get("project_root"))
    script_relpath = str(body.get("script_relpath") or "").strip()
    entry_sha256 = str(body.get("entry_sha256") or "").strip().lower()
    _, perr = verify_pinned_script(project_root, script_relpath, entry_sha256)
    if perr:
        raise ValueError(f"script pin verification failed: {perr}")

    allowlist = body.get("input_allowlist")
    if not isinstance(allowlist, list) or not allowlist or len(allowlist) > MAX_ALLOWLIST_ENTRIES:
        raise ValueError(f"input_allowlist must be a non-empty list of 1..{MAX_ALLOWLIST_ENTRIES} project-relative paths/globs")
    clean_allow = sorted({_clean_rel_pattern(p, "input_allowlist") for p in allowlist})

    excludes = body.get("exclude_globs") or []
    if not isinstance(excludes, list) or len(excludes) > MAX_EXCLUDE_ENTRIES:
        raise ValueError(f"exclude_globs must be a list of <= {MAX_EXCLUDE_ENTRIES} relative patterns")
    clean_excl = sorted({_clean_rel_pattern(p, "exclude_globs") for p in excludes})
    # Validate allowlist can be scanned within bounds right at registration!
    scan_inputs(project_root, clean_allow, clean_excl)

    spec_str = str(body.get("spec") or "every:6h").strip()
    tz = str(body.get("tz") or "local").strip() or "local"
    is_owner = actor in ("owner", "system") or barrier.unlimited((hub.s.agent(actor) or {}).get("project"))
    canon_spec, _ = schedules.parse_spec(spec_str, is_owner=is_owner)
    nxt = schedules.next_run_after(canon_spec, tz, is_owner=is_owner)

    threads = int(body.get("threads") if body.get("threads") is not None else DEFAULT_THREADS)
    mem_mib = int(body.get("mem_mib") if body.get("mem_mib") is not None else DEFAULT_MEM_MIB)
    max_wall_s = int(body.get("max_wall_s") if body.get("max_wall_s") is not None else DEFAULT_WALL_S)
    priority = int(body.get("priority") if body.get("priority") is not None else DEFAULT_PRIORITY)
    if not (MIN_THREADS <= threads <= MAX_THREADS):
        raise ValueError(f"threads must be in {MIN_THREADS}..{MAX_THREADS}")
    if not (MIN_MEM_MIB <= mem_mib <= MAX_MEM_MIB):
        raise ValueError(f"mem_mib must be in {MIN_MEM_MIB}..{MAX_MEM_MIB}")
    if not (MIN_WALL_S <= max_wall_s <= MAX_WALL_S):
        raise ValueError(f"max_wall_s must be in {MIN_WALL_S}..{MAX_WALL_S}")
    if not (MIN_PRIORITY <= priority <= MAX_PRIORITY):
        raise ValueError(f"priority must be in {MIN_PRIORITY}..{MAX_PRIORITY} (low priority required)")

    enabled_opt = _strict_opt_bool(body.get("enabled"), "enabled")
    enabled = False if enabled_opt is None else enabled_opt
    quiet_opt = _strict_opt_bool(body.get("quiet"), "quiet")
    quiet = True if quiet_opt is None else quiet_opt
    if not quiet:
        raise ValueError("quiet=true is required for sb_local_checks_v1 (0 owner pings / 0 LLM wakeups)")

    ts = now()
    with hub.s.tx():
        existing = hub.s.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
        if existing:
            cid = existing["id"]
            hub.s.x(
                """UPDATE local_check_specs SET
                     kind=?, enabled=?, check_version=?, script_relpath=?, entry_sha256=?,
                     project_root=?, input_allowlist_json=?, exclude_globs_json=?, spec=?, tz=?,
                     threads=?, mem_mib=?, max_wall_s=?, priority=?, quiet=?,
                     next_run_at=?, registered_by=?, updated_at=?
                   WHERE id=?""",
                (kind, int(enabled), check_version, script_relpath, entry_sha256, project_root,
                 json.dumps(clean_allow), json.dumps(clean_excl), canon_spec, tz,
                 threads, mem_mib, max_wall_s, priority, int(quiet), nxt, actor, ts, cid),
            )
        else:
            cid = new_id("lchk")
            hub.s.x(
                """INSERT INTO local_check_specs(
                     id, project, name, kind, enabled, paused, check_version, script_relpath,
                     entry_sha256, project_root, input_allowlist_json, exclude_globs_json,
                     spec, tz, threads, mem_mib, max_wall_s, priority, quiet,
                     next_run_at, registered_by, created_at, updated_at
                   ) VALUES(?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, project, name, kind, int(enabled), check_version, script_relpath, entry_sha256,
                 project_root, json.dumps(clean_allow), json.dumps(clean_excl), canon_spec, tz,
                 threads, mem_mib, max_wall_s, priority, int(quiet), nxt, actor, ts, ts),
            )
    row = hub.s.one("SELECT * FROM local_check_specs WHERE id=?", (cid,))
    return {"schema": SCHEMA_VERSION, "check": _spec_view(row), "boundaries": dict(BOUNDARIES)}


def mutate_check(hub, project, name, action, *, actor="owner"):
    """Lead/owner-only enable, disable, pause, resume, or delete for a registered local check."""
    ensure_schema(hub.s)
    _require_lead_or_owner(hub, project, actor)
    act = (action or "").strip().lower()
    if act not in ("enable", "disable", "pause", "resume", "delete"):
        raise ValueError("action must be enable|disable|pause|resume|delete")
    row = hub.s.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
    if not row:
        raise LookupError(f"local check {name!r} not found in project {project!r}")
    ts = now()
    if act == "delete":
        with hub.s.tx():
            hub.s.x("DELETE FROM local_check_runs WHERE check_id=?", (row["id"],))
            hub.s.x("DELETE FROM local_check_specs WHERE id=?", (row["id"],))
        return {"schema": SCHEMA_VERSION, "project": project, "name": name, "deleted": True}

    with hub.s.tx():
        if act == "enable":
            nxt = schedules.next_run_after(row["spec"], row["tz"], is_owner=True)
            hub.s.x("UPDATE local_check_specs SET enabled=1, paused=0, next_run_at=?, updated_at=? WHERE id=?",
                    (nxt, ts, row["id"]))
        elif act == "disable":
            hub.s.x("UPDATE local_check_specs SET enabled=0, updated_at=? WHERE id=?", (ts, row["id"]))
        elif act == "pause":
            hub.s.x("UPDATE local_check_specs SET paused=1, updated_at=? WHERE id=?", (ts, row["id"]))
        elif act == "resume":
            nxt = schedules.next_run_after(row["spec"], row["tz"], is_owner=True)
            hub.s.x("UPDATE local_check_specs SET paused=0, next_run_at=?, updated_at=? WHERE id=?",
                    (nxt, ts, row["id"]))
    return {"schema": SCHEMA_VERSION, "check": _spec_view(hub.s.one("SELECT * FROM local_check_specs WHERE id=?", (row["id"],)))}


# ---------- Zero-LLM Execution, Dry-Run & Reconciliation ----------

def _has_in_flight(store, check_row):
    r = store.one(
        "SELECT id, queue_item_id, job_id FROM local_check_runs WHERE check_id=? AND status IN ('queued','running') LIMIT 1",
        (check_row["id"],),
    )
    if r:
        return r
    q = store.one(
        "SELECT id, job_id FROM project_queue WHERE project=? AND key LIKE ? AND state IN ('queued','claimed','running') LIMIT 1",
        (check_row["project"], f"lchk:{check_row['name']}:%"),
    )
    return q


def dry_run_check(hub, project, name, *, now_s=None):
    """Strictly read-only preview: verifies pin, bounds, HALT, single-flight, and input_hash (0 writes, 0 spawns)."""
    ensure_schema(hub.s)
    row = hub.s.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
    if not row:
        raise LookupError(f"local check {name!r} not found in project {project!r}")
    spec = _spec_view(row)
    halted = _is_halted(hub)
    devbox_ok, devbox_err, _ = _devbox_available(hub)
    in_flight = _has_in_flight(hub.s, row)
    _, pin_err = verify_pinned_script(spec["project_root"], spec["script_relpath"], spec["entry_sha256"])

    scan = None
    scan_err = ""
    try:
        scan = scan_inputs(spec["project_root"], spec["input_allowlist"], spec["exclude_globs"])
    except (InputBoundsError, ValueError) as e:
        scan_err = str(e)

    comp_hash = (
        compute_composite_hash(spec["check_version"], spec["entry_sha256"], scan["input_hash"])
        if scan else ""
    )
    unchanged = bool(comp_hash and spec["last_completed_composite_hash"] == comp_hash)

    if halted:
        decision = "would_skip_halt"
    elif not devbox_ok:
        decision = "would_defer_host_unavailable"
    elif in_flight:
        decision = "would_skip_in_flight"
    elif pin_err:
        decision = "would_block_pin_mismatch"
    elif scan_err:
        decision = "would_block_input_bounds"
    elif unchanged:
        decision = "would_skip_unchanged"
    else:
        decision = "would_dispatch"

    return {
        "schema": SCHEMA_VERSION,
        "dry_run": True,
        "project": project,
        "check_name": name,
        "enabled": spec["enabled"],
        "paused": spec["paused"],
        "decision": decision,
        "devbox_ok": devbox_ok,
        "devbox_error": devbox_err,
        "halted": halted,
        "in_flight": bool(in_flight),
        "pin_ok": not bool(pin_err),
        "pin_error": pin_err,
        "scan_error": scan_err,
        "file_count": scan["file_count"] if scan else 0,
        "total_input_bytes": scan["total_input_bytes"] if scan else 0,
        "input_hash": scan["input_hash"] if scan else "",
        "composite_hash": comp_hash,
        "last_completed_composite_hash": spec["last_completed_composite_hash"],
        "last_completed_result_hash": spec["last_completed_result_hash"],
        "queue_key": f"lchk:{name}:{comp_hash[:12]}" if comp_hash else "",
        "pool": "devbox_cpu",
        "host": "devbox",
        "priority": spec["priority"],
        "owner_notified": False,
        "agent_notified": False,
        "boundaries": dict(BOUNDARIES),
    }


def _prune_old_runs(store, check_id):
    rows = store.q(
        "SELECT id FROM local_check_runs WHERE check_id=? ORDER BY created_at DESC LIMIT -1 OFFSET ?",
        (check_id, MAX_RETAINED_RUNS),
    )
    if rows:
        for r in rows:
            store.x("DELETE FROM local_check_runs WHERE id=?", (r["id"],))


def _unlink_quiet(path):
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _sweep_orphan_scratch(store, now_ep):
    sdir = _scratch_dir(store)
    try:
        for fn in os.listdir(sdir):
            full = os.path.join(sdir, fn)
            try:
                if os.path.isfile(full) and (now_ep - os.path.getmtime(full)) > ORPHAN_SCRATCH_TTL_S:
                    os.unlink(full)
            except OSError:
                pass
    except OSError:
        pass


def _reconcile_running(hub, project=None, *, now_ep=None):
    store = hub.s
    ts = iso_from_epoch(time.time() if now_ep is None else float(now_ep))
    sdir = _scratch_dir(store)
    sql = "SELECT * FROM local_check_runs WHERE status IN ('queued','running')"
    args = []
    if project:
        sql += " AND project=?"
        args.append(project)
    active_runs = store.q(sql + " ORDER BY created_at ASC", tuple(args))
    reconciled = []

    for run in active_runs:
        jid = run["job_id"]
        job = store.one("SELECT * FROM jobs WHERE id=?", (jid,)) if jid else None
        if job and job["state"] not in jobs.FINAL:
            continue

        stdin_p = os.path.join(sdir, f"{run['id']}.stdin.json")
        res_p = os.path.join(sdir, f"{run['id']}.result.json")
        res_doc = None
        if os.path.exists(res_p):
            try:
                with open(res_p, "r", encoding="utf-8") as f:
                    res_doc = json.load(f)
            except (OSError, ValueError):
                res_doc = None

        job_state = job["state"] if job else "missing"
        job_exit = job["exit_code"] if job else None
        spec_row = store.one("SELECT * FROM local_check_specs WHERE id=?", (run["check_id"],))
        prior_res_hash = spec_row["last_completed_result_hash"] if spec_row else None

        final_status = "failed"
        exit_code = job_exit
        res_status = ""
        res_summary = ""
        res_hash = None
        res_changed = 0
        res_json = "{}"
        err_msg = ""
        net_iso = 0

        if isinstance(res_doc, dict):
            net_iso = int(bool(res_doc.get("net_isolated")))
            if res_doc.get("exit_code") is not None:
                exit_code = int(res_doc["exit_code"])
            if res_doc.get("ok") is True and res_doc.get("run_status") == "completed" and exit_code == 0 and job_state in ("finished", "done"):
                compact = res_doc.get("result")
                if isinstance(compact, dict) and compact.get("schema") == local_check_exec.STDOUT_SCHEMA:
                    final_status = "completed"
                    res_status = str(compact.get("status") or "")
                    res_summary = str(compact.get("summary") or "")[:local_check_exec.MAX_SUMMARY_CHARS]
                    res_json = _canon(compact)
                    res_hash = _sha256_str(res_json)
                    res_changed = int(prior_res_hash is not None and res_hash != prior_res_hash)
                else:
                    final_status = "invalid_output"
                    err_msg = "malformed_result_file"
            else:
                final_status = str(res_doc.get("run_status") or "failed")
                if final_status == "completed":
                    final_status = "failed"
                err_msg = str(res_doc.get("error") or job_state)[:400]
        else:
            if job_state == "timeout":
                final_status = "timeout"
            else:
                final_status = "failed"
            err_msg = (job.get("reason") if job else None) or f"job_{job_state}_no_result_file"

        with store.tx():
            cur = store.x(
                """UPDATE local_check_runs SET
                     status=?, exit_code=?, result_status=?, result_summary=?,
                     result_hash=?, prior_result_hash=?, result_changed=?,
                     result_json=?, error=?, net_isolated=?, finished_at=?
                   WHERE id=? AND status IN ('queued','running')""",
                (final_status, exit_code, res_status, res_summary, res_hash,
                 prior_res_hash if final_status == "completed" else None, res_changed,
                 res_json, err_msg, net_iso, ts, run["id"]),
            )
            if cur.rowcount == 1:
                if final_status == "completed":
                    # ONLY valid completed exit-0 advances last_completed_*!
                    store.x(
                        """UPDATE local_check_specs SET
                             last_status='completed',
                             last_completed_run_id=?,
                             last_completed_composite_hash=?,
                             last_completed_result_hash=?,
                             last_completed_at=?,
                             updated_at=?
                           WHERE id=?""",
                        (run["id"], run["composite_hash"], res_hash, ts, ts, run["check_id"]),
                    )
                else:
                    # Failed/timeout/pin_mismatch NEVER advance last_completed_*!
                    store.x(
                        "UPDATE local_check_specs SET last_status=?, updated_at=? WHERE id=?",
                        (final_status, ts, run["check_id"]),
                    )
                _prune_old_runs(store, run["check_id"])

        # Reconcile canonical project_queue item cleanly
        qid = run["queue_item_id"]
        if qid:
            try:
                qrow = store.one("SELECT state FROM project_queue WHERE id=? AND project=?", (qid, run["project"]))
                if qrow and qrow["state"] in queues.ACTIVE_STATES:
                    if final_status == "completed":
                        queues.transition(
                            store, run["project"], qid, "done",
                            {"result_summary": f"{res_status}: {res_summary}"[:240], "notes": f"run={run['id']} hash={(res_hash or '')[:12]}"},
                            actor="system",
                        )
                    else:
                        queues.transition(
                            store, run["project"], qid, "fail",
                            {"error": f"{final_status}: {err_msg}"[:240]},
                            actor="system",
                        )
            except Exception:
                pass

        # Clean up ephemeral stdin & result scratch files immediately after DB commit
        _unlink_quiet(stdin_p)
        _unlink_quiet(res_p)
        reconciled.append({"run_id": run["id"], "check_name": run["check_name"], "status": final_status,
                           "result_hash": res_hash, "prior_result_hash": prior_res_hash if final_status == "completed" else None,
                           "result_changed": bool(res_changed)})
    return reconciled


def _devbox_available(hub):
    """True iff local host `devbox` is configured and reachable (zero remote fallback allowed)."""
    try:
        cfg = hosts.load_config()
    except Exception:
        cfg = {"hosts": [{"name": "devbox"}]}
    hnames = [h.get("name") for h in (cfg.get("hosts") or []) if h.get("name")]
    if "devbox" not in hnames:
        return False, "devbox_not_in_hosts_config", []
    other_hosts = sorted(n for n in hnames if n != "devbox")
    hrow = hub.s.one("SELECT ok, error FROM hosts WHERE name='devbox'")
    if hrow is not None and not int(hrow.get("ok") or 0):
        return False, f"devbox_unavailable({hrow.get('error') or 'unreachable'})", other_hosts
    return True, "", other_hosts


def _record_skip_or_error(store, spec_row, slot, status, *, now_ep, next_run_at, input_hash="", composite_hash="",
                          file_count=0, total_input_bytes=0, error="", preserve_schedule=False):
    ts = iso_from_epoch(now_ep)
    rid = new_id("lcr")
    with store.tx():
        cur = store.x(
            """INSERT OR IGNORE INTO local_check_runs(
                 id, check_id, project, check_name, slot, status,
                 check_version, entry_sha256, input_hash, composite_hash,
                 file_count, total_input_bytes, error, started_at, finished_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rid, spec_row["id"], spec_row["project"], spec_row["name"], slot, status,
             spec_row["check_version"], spec_row["entry_sha256"], input_hash, composite_hash,
             int(file_count), int(total_input_bytes), str(error or "")[:400], ts, ts, ts),
        )
        # Never overwrite last_completed_* on skip or error!
        if preserve_schedule:
            store.x(
                "UPDATE local_check_specs SET last_run_at=?, last_status=?, updated_at=? WHERE id=?",
                (ts, status, ts, spec_row["id"]),
            )
        else:
            store.x(
                "UPDATE local_check_specs SET last_run_at=?, last_status=?, next_run_at=?, updated_at=? WHERE id=?",
                (ts, status, next_run_at, ts, spec_row["id"]),
            )
        if cur.rowcount == 1:
            _prune_old_runs(store, spec_row["id"])
    return {"run_id": rid, "check_name": spec_row["name"], "status": status, "error": error}


def _dispatch_one(hub, spec_row, slot, *, now_ep, dry_run=False, submit_fn=None, preserve_schedule=False):
    store = hub.s
    spec = _spec_view(spec_row)
    ts = iso_from_epoch(now_ep)
    slot_ep = epoch(slot) if (slot and not str(slot).startswith("manual:")) else now_ep
    nxt = spec_row["next_run_at"] if preserve_schedule else schedules.next_run_after(
        spec["spec"], spec["tz"], after_ts=max(now_ep, slot_ep), is_owner=True,
    )

    # 1. Strict HALT check
    if _is_halted(hub):
        if dry_run:
            return {"check_name": spec["name"], "status": "would_skip_halt"}
        return _record_skip_or_error(store, spec_row, slot, "skipped_halt", now_ep=now_ep, next_run_at=nxt,
                                     error="HALT active", preserve_schedule=preserve_schedule)

    # 2. Hard local devbox availability check (ZERO remote fallback!)
    devbox_ok, devbox_err, other_hosts = _devbox_available(hub)
    if not devbox_ok:
        if dry_run:
            return {"check_name": spec["name"], "status": "would_defer_host_unavailable", "error": devbox_err}
        return _record_skip_or_error(store, spec_row, slot, "deferred_host_unavailable", now_ep=now_ep, next_run_at=nxt,
                                     error=devbox_err, preserve_schedule=preserve_schedule)

    # 3. Single-flight check (never enqueue duplicate in-flight!)
    if _has_in_flight(store, spec_row):
        if dry_run:
            return {"check_name": spec["name"], "status": "would_skip_in_flight"}
        return _record_skip_or_error(store, spec_row, slot, "skipped_in_flight", now_ep=now_ep, next_run_at=nxt,
                                     error="previous run still in flight", preserve_schedule=preserve_schedule)

    # 4. Fail-closed entry_sha256 + regular file + no-symlink re-verification
    _, pin_err = verify_pinned_script(spec["project_root"], spec["script_relpath"], spec["entry_sha256"])
    if pin_err:
        if dry_run:
            return {"check_name": spec["name"], "status": "would_block_pin_mismatch", "error": pin_err}
        return _record_skip_or_error(store, spec_row, slot, "pin_mismatch", now_ep=now_ep, next_run_at=nxt,
                                     error=pin_err, preserve_schedule=preserve_schedule)

    # 5. Bounded input allowlist scan & composite hash
    try:
        scan = scan_inputs(spec["project_root"], spec["input_allowlist"], spec["exclude_globs"])
    except (InputBoundsError, ValueError) as e:
        if dry_run:
            return {"check_name": spec["name"], "status": "would_block_input_bounds", "error": str(e)}
        return _record_skip_or_error(store, spec_row, slot, "input_bounds_exceeded", now_ep=now_ep, next_run_at=nxt,
                                     error=str(e), preserve_schedule=preserve_schedule)

    comp_hash = compute_composite_hash(spec["check_version"], spec["entry_sha256"], scan["input_hash"])

    # 6. Compare ONLY against LAST completed run (so A->B->A re-runs!)
    if spec["last_completed_composite_hash"] and comp_hash == spec["last_completed_composite_hash"]:
        if dry_run:
            return {"check_name": spec["name"], "status": "would_skip_unchanged", "composite_hash": comp_hash}
        return _record_skip_or_error(
            store, spec_row, slot, "skipped_unchanged", now_ep=now_ep, next_run_at=nxt,
            input_hash=scan["input_hash"], composite_hash=comp_hash,
            file_count=scan["file_count"], total_input_bytes=scan["total_input_bytes"],
            preserve_schedule=preserve_schedule,
        )

    if dry_run:
        return {"check_name": spec["name"], "status": "would_dispatch", "composite_hash": comp_hash,
                "queue_key": f"lchk:{spec['name']}:{comp_hash[:12]}"}

    # 7. Atomic SQLite CAS on (check_id, slot) so concurrent ticks/restarts never double-dispatch!
    rid = new_id("lcr")
    with store.tx():
        cur = store.x(
            """INSERT OR IGNORE INTO local_check_runs(
                 id, check_id, project, check_name, slot, status,
                 check_version, entry_sha256, input_hash, composite_hash,
                 file_count, total_input_bytes, started_at, created_at
               ) VALUES(?,?,?,?,?,'queued',?,?,?,?,?,?,?,?)""",
            (rid, spec["id"], spec["project"], spec["name"], slot,
             spec["check_version"], spec["entry_sha256"], scan["input_hash"], comp_hash,
             scan["file_count"], scan["total_input_bytes"], ts, ts),
        )
        if cur.rowcount == 0:
            return {"check_name": spec["name"], "status": "duplicate_slot_skipped"}
        if preserve_schedule:
            store.x(
                "UPDATE local_check_specs SET last_run_at=?, last_status='queued', updated_at=? WHERE id=?",
                (ts, ts, spec["id"]),
            )
        else:
            store.x(
                "UPDATE local_check_specs SET last_run_at=?, last_status='queued', next_run_at=?, updated_at=? WHERE id=?",
                (ts, nxt, ts, spec["id"]),
            )

    # 7. Enqueue into canonical project_queue strictly on devbox_cpu (low priority >=80), hub-claim, and launch!
    qkey = f"lchk:{spec['name']}:{comp_hash[:12]}"
    sdir = _scratch_dir(store)
    stdin_p = os.path.join(sdir, f"{rid}.stdin.json")
    res_p = os.path.join(sdir, f"{rid}.result.json")
    exec_script = os.path.abspath(local_check_exec.__file__)
    py_bin = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    wrapper_argv = [
        py_bin, "-IB", exec_script,
        "--stdin-file", stdin_p,
        "--result-file", res_p,
        "--script-relpath", spec["script_relpath"],
        "--max-wall-s", str(spec["max_wall_s"]),
    ]

    stdin_obj = {
        "schema": local_check_exec.STDIN_SCHEMA,
        "project": spec["project"],
        "check_name": spec["name"],
        "check_version": spec["check_version"],
        "run_id": rid,
        "slot": slot,
        "project_root": spec["project_root"],
        "entry_sha256": spec["entry_sha256"],
        "input_hash": scan["input_hash"],
        "composite_hash": comp_hash,
        "prior_completed_run_id": spec["last_completed_run_id"],
        "prior_result_hash": spec["last_completed_result_hash"],
        "files": scan["files"],
    }
    raw_stdin = _canon(stdin_obj).encode("utf-8")
    if len(raw_stdin) > local_check_exec.MAX_STDIN_BYTES:
        stdin_obj["files"] = []
        stdin_obj["files_truncated"] = True
        raw_stdin = _canon(stdin_obj).encode("utf-8")

    qid = None
    try:
        qitem = queues.enqueue(store, spec["project"], {
            "title": f"local-check {spec['name']} ({spec['check_version']})",
            "pool": "devbox_cpu",
            "kind": "local_check",
            "key": qkey,
            "priority": spec["priority"],
            "cwd": spec["project_root"],
            "argv": wrapper_argv,
            "max_attempts": 1,
            "resources": {
                "host": "devbox",
                "threads": spec["threads"],
                "mem_mib": spec["mem_mib"],
                "gpu_mib": 0,
                "max_wall_s": spec["max_wall_s"],
            },
            "payload": {
                "schema": SCHEMA_VERSION,
                "check_id": spec["id"],
                "check_name": spec["name"],
                "run_id": rid,
                "composite_hash": comp_hash,
            },
            "requested_by": "sb-local-checks",
        }, actor="system")
        qid = int(qitem["id"])
        queues.claim(store, spec["project"], "system", pool="devbox_cpu", item_id=qid,
                     lease_s=max(300, spec["max_wall_s"] + 180))

        fd = os.open(stdin_p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw_stdin)

        launcher = submit_fn or jobs.submit
        job_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"lchk-{spec['name']}")[:40].strip("-") or "lchk"
        jview = launcher(hub, {
            "name": job_name,
            "project": spec["project"],
            "agent": "sb-local-checks",
            "from": "system",
            "host": "devbox",
            "exclude_hosts": other_hosts,
            "cwd": spec["project_root"],
            "argv": wrapper_argv,
            "threads": spec["threads"],
            "mem_mib": spec["mem_mib"],
            "gpu_mib": None,
            "hours": round(max(0.02, (spec["max_wall_s"] + 45) / 3600.0), 4),
            "lane": "batch",
            "no_stall_kill": True,
        })
        jid = jview["id"]
        placed_host = jview.get("host")
        if placed_host and placed_host != "devbox":
            try:
                jobs.stop(hub, jid, "system", reason=f"local-check hard devbox pin violation (placed on {placed_host})")
            except Exception:
                pass
            raise RuntimeError(f"hard_devbox_pin_violation(host={placed_host!r})")
        queues.transition(store, spec["project"], qid, "start", {"job_id": jid}, actor="system")
        with store.tx():
            store.x(
                "UPDATE local_check_runs SET status='running', queue_item_id=?, job_id=? WHERE id=?",
                (qid, jid, rid),
            )
            store.x(
                "UPDATE local_check_specs SET last_status='running', updated_at=? WHERE id=?",
                (ts, spec["id"]),
            )
        return {"run_id": rid, "check_name": spec["name"], "status": "running",
                "queue_item_id": qid, "job_id": jid, "composite_hash": comp_hash}
    except Exception as e:
        _unlink_quiet(stdin_p)
        _unlink_quiet(res_p)
        err_s = f"dispatch_error({type(e).__name__}: {e})"[:400]
        with store.tx():
            store.x(
                "UPDATE local_check_runs SET status='failed', queue_item_id=?, error=?, finished_at=? WHERE id=?",
                (qid, err_s, ts, rid),
            )
            store.x("UPDATE local_check_specs SET last_status='failed', updated_at=? WHERE id=?", (ts, spec["id"]))
        if qid:
            try:
                queues.transition(store, spec["project"], qid, "fail", {"error": err_s[:240]}, actor="system")
            except Exception:
                pass
        return {"run_id": rid, "check_name": spec["name"], "status": "failed", "error": err_s}


def run_once_check(hub, project, name, *, actor="owner", now_s=None, submit_fn=None):
    """Lead/owner-only bounded one-shot verify dispatch on devbox_cpu without unpausing or altering cadence.

    Enforces ALL contract guards: HALT, devbox-only (zero remote fallback), single-flight, entry_sha256 pin,
    bounded allowlist scan, A->B->A dedup against last_completed_composite_hash, and quiet=true.
    """
    ensure_schema(hub.s)
    _require_lead_or_owner(hub, project, actor)
    row = hub.s.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
    if not row:
        raise LookupError(f"local check {name!r} not found in project {project!r}")
    now_ep = time.time() if now_s is None else float(now_s)
    slot = f"manual:{iso_from_epoch(now_ep)}:{new_id('m')[-6:]}"
    res = _dispatch_one(hub, row, slot, now_ep=now_ep, dry_run=False, submit_fn=submit_fn, preserve_schedule=True)
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "check_name": name,
        "one_shot": True,
        "result": res,
        "boundaries": dict(BOUNDARIES),
    }


def tick(hub, project=None, *, dry_run=False, now_s=None, submit_fn=None):
    """Hub tick entrypoint (0 new timers, 0 LLM, strictly opt-in): reconcile finished runs & dispatch due checks."""
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    now_iso = iso_from_epoch(now_ep)

    reconciled = [] if dry_run else _reconcile_running(hub, project=project, now_ep=now_ep)
    if not dry_run:
        _sweep_orphan_scratch(store, now_ep)

    sql = "SELECT * FROM local_check_specs WHERE enabled=1 AND paused=0 AND next_run_at IS NOT NULL AND next_run_at <= ?"
    args = [now_iso]
    if project:
        sql += " AND project=?"
        args.append(project)
    due = store.q(sql + " ORDER BY priority ASC, name ASC", tuple(args))
    dispatched = []
    for row in due:
        slot = row["next_run_at"]
        dispatched.append(_dispatch_one(hub, row, slot, now_ep=now_ep, dry_run=dry_run, submit_fn=submit_fn))

    return {
        "schema": SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "reconciled": reconciled,
        "dispatched": dispatched,
    }


# ---------- Read-Only Status & Query Views ----------

def status_view(store, project):
    """Project-scoped summary of registered local checks + last completed result hashes."""
    ensure_schema(store)
    rows = store.q("SELECT * FROM local_check_specs WHERE project=? ORDER BY name ASC", (project,))
    checks = []
    for r in rows:
        v = _spec_view(r)
        if r["last_completed_run_id"]:
            cr = store.one("SELECT * FROM local_check_runs WHERE id=?", (r["last_completed_run_id"],))
            v["last_completed_run"] = _run_view(cr) if cr else None
        else:
            v["last_completed_run"] = None
        checks.append(v)
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "checks": checks,
        "boundaries": dict(BOUNDARIES),
    }


def runs_view(store, project, name, *, completed_only=False, limit=20):
    """Compact run history for one local check (includes result_hash + prior_result_hash)."""
    ensure_schema(store)
    spec = store.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
    if not spec:
        raise LookupError(f"local check {name!r} not found in project {project!r}")
    where = " AND status='completed'" if completed_only else ""
    lim = max(1, min(int(limit or 20), MAX_RETAINED_RUNS))
    rows = store.q(
        f"SELECT * FROM local_check_runs WHERE check_id=?{where} ORDER BY created_at DESC LIMIT ?",
        (spec["id"], lim),
    )
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "check": _spec_view(spec),
        "runs": [_run_view(r) for r in rows],
    }


def latest_view(store, project, name):
    """Return last completed run, previous completed run, and prior_result_hash side by side."""
    ensure_schema(store)
    spec = store.one("SELECT * FROM local_check_specs WHERE project=? AND name=?", (project, name))
    if not spec:
        raise LookupError(f"local check {name!r} not found in project {project!r}")
    done = store.q(
        "SELECT * FROM local_check_runs WHERE check_id=? AND status='completed' ORDER BY created_at DESC LIMIT 2",
        (spec["id"],),
    )
    last_any = store.one(
        "SELECT * FROM local_check_runs WHERE check_id=? ORDER BY created_at DESC LIMIT 1",
        (spec["id"],),
    )
    last_done = _run_view(done[0]) if len(done) >= 1 else None
    prev_done = _run_view(done[1]) if len(done) >= 2 else None
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "check": _spec_view(spec),
        "last_completed": last_done,
        "previous_completed": prev_done,
        "prior_result_hash": last_done["prior_result_hash"] if last_done else None,
        "latest_attempt": _run_view(last_any) if last_any else None,
    }
