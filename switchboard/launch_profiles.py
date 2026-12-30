"""Immutable named Host launch profiles, fail-closed preflight, and 15s post-spawn liveness verification (`sb profile`).

Eliminates probabilistic human/LLM flag, env, and glob drift across `sb run`, `sb chain`, and remote Vast/CPU88 launchers:
  1. Immutable named profiles (`launch_profiles` SQLite table + atomic `launch_profiles.json`) pinning required env
     dicts, required CLI/compile flags, explicit artifact paths/SHA-256 prefixes, glob prohibition, and liveness delay.
  2. Fail-closed Host preflight validating required env keys, non-conflicting pinned env values, required flags,
     no dynamic glob wildcards, and explicit artifact existence + SHA-256 BEFORE process spawn.
  3. Deterministic shell wrapper generation (`--shell`) with 15s post-spawn liveness + exit-0 verification for remote
     Vast / CPU88 launchers, matching native `jobs.py` 15s post-spawn systemd-run verification.
"""
import hashlib
import json
import os
import re
import secrets
import shlex
import threading

from .store import STATE, now, private_dir

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
DEFAULT_LIVENESS_S = 15

# Dynamic glob / shell-expansion patterns that silently pick wrong checkpoints (e.g. e0001 instead of final model.tch)
_GLOB_PATH_RX = re.compile(
    r"(?:"
    r"(?:^|[/=\s'\"])[^\s'\"]*[\*\?][^\s'\"]*(?:\.(?:tch|pt|pth|bin|ckpt|safetensors|gguf|npz|npy|json|jsonl|onnx|so|o|cu|cpp|py)|/)"
    r"|(?:^|[/=\s'\"])(?:/[^\s'\"]*[\*\?\[][^\s'\"]*)"
    r"|\$\(\s*(?:ls|find)\b"
    r"|`\s*(?:ls|find)\b"
    r"|\bls\s+-[a-zA-Z]*t[a-zA-Z]*\b"
    r"|\bglob\.glob\("
    r"|\*\.(?:tch|pt|pth|bin|ckpt|safetensors|gguf|npz|json)\b"
    r"|e0*\d*\*|model\*"
    r")",
    re.I,
)
_EXACT_GLOB_CHARS_RX = re.compile(r"[\*\?\[\]]")

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS launch_profiles (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  env_json TEXT NOT NULL DEFAULT '{}',
  required_env_keys_json TEXT NOT NULL DEFAULT '[]',
  required_flags_json TEXT NOT NULL DEFAULT '[]',
  required_artifacts_json TEXT NOT NULL DEFAULT '[]',
  forbid_globs INTEGER NOT NULL DEFAULT 1,
  liveness_check_s INTEGER NOT NULL DEFAULT 15,
  watch_children INTEGER NOT NULL DEFAULT 0,
  fail_regex TEXT NOT NULL DEFAULT '',
  profile_sha256 TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  retired_reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  UNIQUE(project, name)
);
CREATE INDEX IF NOT EXISTS launch_profiles_proj ON launch_profiles(project, active, name);
"""


def ensure_schema(store):
    """Idempotently create `launch_profiles` table on `store` (once per Store, thread-safe)."""
    if getattr(store, "_launch_profiles_schema_ready", False):
        return
    with _LOCK:
        if getattr(store, "_launch_profiles_schema_ready", False):
            return
        with store.lock:
            if store.db.in_transaction:
                for stmt in SCHEMA.split(";"):
                    s = stmt.strip()
                    if s:
                        store.db.execute(s)
            else:
                store.db.executescript(SCHEMA)
            cols = {r[1] for r in store.db.execute("PRAGMA table_info(launch_profiles)")}
            for col_name, col_def in (
                ("watch_children", "INTEGER NOT NULL DEFAULT 0"),
                ("fail_regex", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in cols:
                    store.db.execute(f"ALTER TABLE launch_profiles ADD COLUMN {col_name} {col_def}")
            store._launch_profiles_schema_ready = True


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _canonical_sha256(spec):
    blob = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _export_profiles(store):
    sd = getattr(store, "state_dir", None) or os.path.expanduser(os.environ.get("SB_STATE", STATE))
    path = os.path.join(sd, "launch_profiles.json")
    try:
        rows = store.q("SELECT * FROM launch_profiles ORDER BY project ASC, name ASC")
        doc = {
            "schema": "sb_launch_profiles_v1",
            "updated_at": now(),
            "profiles": [_row_view(r) for r in rows],
        }
        private_dir(os.path.dirname(path))
        tmp = f"{path}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def _norm_env(raw):
    if not raw:
        return {}
    if isinstance(raw, dict):
        items = raw.items()
    elif isinstance(raw, list):
        items = []
        for s in raw:
            if "=" not in str(s):
                raise ValueError(f"env entry must be KEY=VALUE (got {s!r})")
            k, v = str(s).split("=", 1)
            items.append((k, v))
    else:
        raise ValueError("env must be a dict or list of KEY=VALUE strings")
    out = {}
    for k, v in items:
        ks = str(k).strip()
        if not ENV_KEY_RE.match(ks):
            raise ValueError(f"invalid env key {k!r}")
        out[ks] = str(v)
    return dict(sorted(out.items()))


def _norm_str_list(raw, label):
    if not raw:
        return []
    seq = [raw] if isinstance(raw, str) else list(raw)
    out = []
    seen = set()
    for x in seq:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    if len(out) > 64:
        raise ValueError(f"{label} exceeds 64 entries")
    return out


def _norm_artifacts(raw):
    """Normalize required artifacts into `[{path, sha256, flag}]` (forbids glob wildcards in paths)."""
    if not raw:
        return []
    seq = [raw] if isinstance(raw, (str, dict)) else list(raw)
    out = []
    for item in seq:
        if isinstance(item, str):
            # Format: /abs/path[:sha256][@--flag]
            s = item.strip()
            flag = ""
            if "@" in s:
                s, flag = s.rsplit("@", 1)
                flag = flag.strip()
            sha = ""
            if ":" in s and not s.startswith("http"):
                p_part, sha_part = s.rsplit(":", 1)
                if re.fullmatch(r"[0-9a-fA-F]{8,64}", sha_part.strip()):
                    s, sha = p_part.strip(), sha_part.strip().lower()
            rec = {"path": s, "sha256": sha, "flag": flag}
        elif isinstance(item, dict):
            rec = {
                "path": str(item.get("path") or "").strip(),
                "sha256": str(item.get("sha256") or "").strip().lower(),
                "flag": str(item.get("flag") or "").strip(),
            }
        else:
            raise ValueError(f"invalid artifact spec {item!r}")
        if not rec["path"].startswith("/"):
            raise ValueError(f"required artifact path must be absolute (got {rec['path']!r})")
        if _EXACT_GLOB_CHARS_RX.search(rec["path"]):
            raise ValueError(f"LAUNCH_GLOB_FORBIDDEN: required artifact path must not contain globs ({rec['path']!r})")
        if rec["sha256"] and not re.fullmatch(r"[0-9a-f]{8,64}", rec["sha256"]):
            raise ValueError(f"artifact sha256 must be 8..64 hex chars (got {rec['sha256']!r})")
        out.append(rec)
    return out


def _row_view(r):
    if not r:
        return None
    return {
        "id": r["id"],
        "project": r["project"],
        "name": r["name"],
        "description": r["description"] or "",
        "env": json.loads(r["env_json"] or "{}"),
        "required_env_keys": json.loads(r["required_env_keys_json"] or "[]"),
        "required_flags": json.loads(r["required_flags_json"] or "[]"),
        "required_artifacts": json.loads(r["required_artifacts_json"] or "[]"),
        "forbid_globs": bool(r["forbid_globs"]),
        "liveness_check_s": int(r["liveness_check_s"] if r["liveness_check_s"] is not None else DEFAULT_LIVENESS_S),
        "watch_children": bool(r.get("watch_children") if hasattr(r, "get") else r["watch_children"]),
        "fail_regex": (r.get("fail_regex") if hasattr(r, "get") else r["fail_regex"]) or "",
        "profile_sha256": r["profile_sha256"],
        "active": bool(r["active"]),
        "retired_reason": r["retired_reason"] or "",
        "actor": r["actor"] or "owner",
        "created_at": r["created_at"],
    }


def create_profile(store, project, b, *, actor="owner"):
    """Create an immutable named launch profile (idempotent on exact same spec; refuses mutation of existing names)."""
    ensure_schema(store)
    proj = (project or "").strip()
    if not proj:
        raise ValueError("project is required")
    name = (b.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError(f"invalid profile name {name!r} (letters/digits/._:- up to 64 chars)")
    desc = " ".join(str(b.get("description") or b.get("desc") or "").split())[:300]
    env = _norm_env(b.get("env"))
    req_env = _norm_str_list(b.get("required_env_keys") or b.get("require_env"), "required_env_keys")
    for k in req_env:
        if not ENV_KEY_RE.match(k):
            raise ValueError(f"invalid required_env key {k!r}")
    # Every pinned env key is implicitly required too!
    for k in env:
        if k not in req_env:
            req_env.append(k)
    req_env = sorted(set(req_env))
    req_flags = _norm_str_list(b.get("required_flags") or b.get("require_flag"), "required_flags")
    req_arts = _norm_artifacts(b.get("required_artifacts") or b.get("artifacts"))
    forbid_globs = bool(b.get("forbid_globs", True))
    live_s = int(b["liveness_check_s"]) if b.get("liveness_check_s") is not None else DEFAULT_LIVENESS_S
    if not (0 <= live_s <= 120):
        raise ValueError("liveness_check_s must be 0..120")
    watch_children = bool(b.get("watch_children", False))
    fail_regex = str(b.get("fail_regex") or "").strip()[:400]
    if fail_regex:
        try:
            re.compile(fail_regex)
        except re.error as e:
            raise ValueError(f"invalid fail_regex {fail_regex!r}: {e}")

    if forbid_globs:
        for k, v in env.items():
            if _GLOB_PATH_RX.search(v):
                raise ValueError(f"LAUNCH_GLOB_FORBIDDEN: pinned env {k}={v!r} contains a dynamic glob pattern")

    spec = {
        "env": env,
        "required_env_keys": req_env,
        "required_flags": req_flags,
        "required_artifacts": req_arts,
        "forbid_globs": forbid_globs,
        "liveness_check_s": live_s,
    }
    if watch_children:
        spec["watch_children"] = True
    if fail_regex:
        spec["fail_regex"] = fail_regex
    sha = _canonical_sha256(spec)
    ts = now()
    with _LOCK:
        cur = store.one("SELECT * FROM launch_profiles WHERE project=? AND name=?", (proj, name))
        if cur:
            if cur["profile_sha256"] == sha and cur["active"]:
                return {**_row_view(cur), "idempotent": True}
            raise ValueError(
                f"PROFILE_IMMUTABLE: launch profile {proj}/{name} already exists (sha={cur['profile_sha256'][:12]}, "
                f"active={bool(cur['active'])}). Create a new versioned profile name instead of mutating it."
            )
        pid = f"lp-{secrets.token_hex(4)}"
        store.x(
            "INSERT INTO launch_profiles(id,project,name,description,env_json,required_env_keys_json,"
            "required_flags_json,required_artifacts_json,forbid_globs,liveness_check_s,watch_children,fail_regex,"
            "profile_sha256,active,retired_reason,actor,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,'',?,?)",
            (pid, proj, name, desc, json.dumps(env, sort_keys=True), json.dumps(req_env),
             json.dumps(req_flags), json.dumps(req_arts), int(forbid_globs), live_s, int(watch_children),
             fail_regex, sha, actor, ts),
        )
        row = store.one("SELECT * FROM launch_profiles WHERE id=?", (pid,))
    _export_profiles(store)
    return {**_row_view(row), "idempotent": False}


def get_profile(store, project, name):
    """Fetch one named launch profile (checks project first, then global `*`)."""
    ensure_schema(store)
    nm = (name or "").strip()
    if not nm:
        raise ValueError("profile name is required")
    row = store.one("SELECT * FROM launch_profiles WHERE project=? AND name=?", (project, nm))
    if not row and project != "*":
        row = store.one("SELECT * FROM launch_profiles WHERE project='*' AND name=?", (nm,))
    if not row:
        raise LookupError(f"UNKNOWN_LAUNCH_PROFILE: {project}/{nm} not found")
    return _row_view(row)


def list_profiles(store, project=None, *, include_retired=False):
    """List named launch profiles for `project` (plus global `*`), or all projects when `project is None`."""
    ensure_schema(store)
    sql = "SELECT * FROM launch_profiles WHERE 1=1"
    args = []
    if project:
        sql += " AND project IN (?, '*')"
        args.append(project)
    if not include_retired:
        sql += " AND active=1"
    sql += " ORDER BY project ASC, name ASC"
    rows = store.q(sql, args)
    return {"project": project or "*", "profiles": [_row_view(r) for r in rows], "count": len(rows)}


def retire_profile(store, project, name, *, reason="", actor="owner"):
    """Retire an immutable launch profile (prevents future launches without deleting history)."""
    ensure_schema(store)
    with _LOCK:
        row = store.one("SELECT * FROM launch_profiles WHERE project=? AND name=?", (project, name))
        if not row:
            raise LookupError(f"UNKNOWN_LAUNCH_PROFILE: {project}/{name} not found")
        store.x(
            "UPDATE launch_profiles SET active=0, retired_reason=? WHERE id=?",
            ((reason or f"retired by {actor}")[:240], row["id"]),
        )
        row2 = store.one("SELECT * FROM launch_profiles WHERE id=?", (row["id"],))
    _export_profiles(store)
    return _row_view(row2)


def _flag_present(argv, flag):
    """Check whether required flag `flag` appears in `argv` (exact token, `--flag=val`, `re:...`, or inside `sh -c`)."""
    if flag.startswith("re:"):
        rx = re.compile(flag[3:])
        return bool(rx.search(" ".join(argv)))
    for tok in argv:
        if tok == flag or tok.startswith(flag + "="):
            return True
    # Also support `bash -c "..."` / `sh -c "..."` wrapper scripts where flags sit inside the command string
    if len(argv) >= 3 and os.path.basename(argv[0]) in ("sh", "bash", "zsh") and "-c" in argv[:-1]:
        body = argv[argv.index("-c") + 1]
        if re.search(rf"(?:^|\s){re.escape(flag)}(?:=|\s|$)", body):
            return True
    return False


def _flag_arg_value(argv, flag):
    """Extract the argument value passed to `flag` in `argv` (`--qrow /path` or `--qrow=/path`), or None."""
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    if len(argv) >= 3 and os.path.basename(argv[0]) in ("sh", "bash", "zsh") and "-c" in argv[:-1]:
        body = argv[argv.index("-c") + 1]
        m = re.search(rf"(?:^|\s){re.escape(flag)}(?:=|\s+)([^\s'\"]+|'[^']*'|\"[^\"]*\")", body)
        if m:
            return m.group(1).strip("'\"")
    return None


def _detect_globs(argv, env):
    hits = []
    for tok in (argv or ()):
        s = str(tok)
        if _GLOB_PATH_RX.search(s):
            hits.append(f"argv:{s[:80]}")
    for k, v in (env or {}).items():
        if _GLOB_PATH_RX.search(str(v)):
            hits.append(f"env:{k}={str(v)[:60]}")
    return hits


def render_remote_shell(profile, merged_env, argv, *, watch_children=None, fail_regex=None):
    """Render a deterministic remote launcher shell with pinned env, 15s liveness, and optional child/stderr watcher."""
    exports = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in sorted(merged_env.items()))
    cmd_q = " ".join(shlex.quote(str(a)) for a in argv)
    live_s = int(profile.get("liveness_check_s") or 0)
    w_child = bool(profile.get("watch_children")) if watch_children is None else bool(watch_children)
    f_rx = str(profile.get("fail_regex") or "").strip() if fail_regex is None else str(fail_regex or "").strip()
    if live_s <= 0 and not w_child and not f_rx:
        return f"export SB_LAUNCH_PROFILE={shlex.quote(profile['name'])} {exports}; exec {cmd_q}"

    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile["name"])[:24]
    pname_q = shlex.quote(profile["name"])
    proj_q = shlex.quote(profile.get("project") or "switchboard")

    watcher_block = ""
    watcher_cleanup = ""
    if w_child or f_rx:
        f_rx_q = shlex.quote(f_rx)
        w_flag = "1" if w_child else "0"
        # Pure-POSIX/bash watcher: tracks multi-arm worker children (seen alive >=2 polls so short utilities don't noise)
        # and continuously scans new log/stderr lines for fail_regex; emits loud structured alerts to stderr + optional SB_HUB.
        watcher_block = (
            f"_SB_ALERT_LOG=\"${{_SB_LOG}}.alerts\"; "
            f"_sb_emit_alert() {{ "
            f"  local _msg=\"$1\"; "
            f"  echo \"$_msg\" >&2; "
            f"  echo \"$(date -u +%Y-%m-%dT%H:%M:%SZ) $_msg\" >>\"$_SB_ALERT_LOG\"; "
            f"  if [ -n \"${{SB_ALERT_CMD:-}}\" ]; then (eval \"$SB_ALERT_CMD\" \"$_msg\") >/dev/null 2>&1 || true; "
            f"  elif [ -n \"${{SB_HUB:-}}\" ]; then "
            f"    command -v curl >/dev/null 2>&1 && curl -sf --max-time 3 -X POST \"${{SB_HUB%/}}/api/notifications\" "
            f"      -H 'Content-Type: application/json' "
            f"      -d \"{{\\\"project\\\":{json.dumps(profile.get('project') or 'switchboard')},\\\"kind\\\":\\\"remote_watcher\\\",\\\"level\\\":\\\"need\\\",\\\"body\\\":$(python3 -c 'import json,sys;print(json.dumps(sys.argv[1]))' \"$_msg\" 2>/dev/null || echo '\\\"remote watcher alert\\\"')}}\" >/dev/null 2>&1 || true; "
            f"  fi; "
            f"}}; "
            f"(_SB_LAST_LINE=0; _SB_F_RX={f_rx_q}; _SB_WATCH_CH={w_flag}; _SB_POLL_S=${{SB_WATCH_POLL_S:-5}}; _SB_SEEN_DIR=$(mktemp -d /tmp/sb-w-{safe_tag}.XXXXXX); "
            f"trap 'rm -rf \"$_SB_SEEN_DIR\"' EXIT; "
            f"while kill -0 \"$_SB_PID\" 2>/dev/null; do "
            f"  sleep \"$_SB_POLL_S\"; "
            f"  if [ -n \"$_SB_F_RX\" ] && [ -f \"$_SB_LOG\" ]; then "
            f"    _SB_CUR_LINES=$(wc -l <\"$_SB_LOG\" 2>/dev/null || echo 0); "
            f"    if [ \"$_SB_CUR_LINES\" -gt \"$_SB_LAST_LINE\" ]; then "
            f"      _SB_HITS=$(sed -n \"$((_SB_LAST_LINE + 1)),${{_SB_CUR_LINES}}p\" \"$_SB_LOG\" | grep -nE \"$_SB_F_RX\" | head -n 3); "
            f"      _SB_LAST_LINE=$_SB_CUR_LINES; "
            f"      if [ -n \"$_SB_HITS\" ]; then "
            f"        _sb_emit_alert \"SB_REMOTE_FAIL_REGEX_HIT project={proj_q} profile={pname_q} parent=$_SB_PID log=$_SB_LOG pattern=$_SB_F_RX hit=$(echo \"$_SB_HITS\" | tr '\\n' '; ')\"; "
            f"      fi; "
            f"    fi; "
            f"  fi; "
            f"  if [ \"$_SB_WATCH_CH\" = \"1\" ] && kill -0 \"$_SB_PID\" 2>/dev/null; then "
            f"    _SB_DESC=$(ps -eo pid=,ppid=,comm= 2>/dev/null | awk -v root=\"$_SB_PID\" '"
            f"      {{p[$1]=$2; c[$1]=$3}} "
            f"      END {{ for (k in p) {{ cur=k; while (cur && cur!=1) {{ if (p[cur]==root) {{ print k\" \"c[k]; break }} cur=p[cur] }} }} }}'); "
            f"    _SB_LIVE_N=$(printf '%s\\n' \"$_SB_DESC\" | awk 'NF>0{{n++}} END{{print n+0}}'); "
            f"    printf '%s\\n' \"$_SB_DESC\" | while read -r _cp _cc; do "
            f"      [ -n \"$_cp\" ] || continue; "
            f"      _cnt=0; [ -f \"$_SB_SEEN_DIR/$_cp.cnt\" ] && _cnt=$(cat \"$_SB_SEEN_DIR/$_cp.cnt\"); "
            f"      echo $((_cnt + 1)) >\"$_SB_SEEN_DIR/$_cp.cnt\"; echo \"$_cc\" >\"$_SB_SEEN_DIR/$_cp.comm\"; "
            f"    done; "
            f"    for _f in \"$_SB_SEEN_DIR\"/*.cnt; do "
            f"      [ -f \"$_f\" ] || continue; "
            f"      _cp=$(basename \"$_f\" .cnt); _cnt=$(cat \"$_f\"); "
            f"      if [ \"$_cnt\" -ge 2 ] && ! kill -0 \"$_cp\" 2>/dev/null && [ \"$_SB_LIVE_N\" -ge 1 ] && kill -0 \"$_SB_PID\" 2>/dev/null; then "
            f"        _cc=$(cat \"$_SB_SEEN_DIR/$_cp.comm\" 2>/dev/null || echo unknown); "
            f"        rm -f \"$_SB_SEEN_DIR/$_cp.cnt\" \"$_SB_SEEN_DIR/$_cp.comm\"; "
            f"        _sb_emit_alert \"SB_REMOTE_CHILD_EARLY_EXIT project={proj_q} profile={pname_q} child_pid=$_cp comm=$_cc parent=$_SB_PID siblings=$_SB_LIVE_N log=$_SB_LOG\"; "
            f"      fi; "
            f"    done; "
            f"  fi; "
            f"done) & _SB_W_PID=$!; "
        )
        watcher_cleanup = "kill \"$_SB_W_PID\" 2>/dev/null || true; wait \"$_SB_W_PID\" 2>/dev/null || true; "

    if live_s <= 0:
        return (
            f"set -u; export SB_LAUNCH_PROFILE={pname_q} {exports}; "
            f"_SB_LOG=$(mktemp /tmp/sb-lp-{safe_tag}.XXXXXX.log); "
            f"({cmd_q}) >\"$_SB_LOG\" 2>&1 & _SB_PID=$!; "
            f"{watcher_block}"
            f"wait \"$_SB_PID\"; _SB_RC=$?; {watcher_cleanup}exit \"$_SB_RC\""
        )

    # Self-contained liveness + continuous watcher (when enabled) so silent crashes & sub-arm exits fail loudly
    return (
        f"set -u; export SB_LAUNCH_PROFILE={pname_q} {exports}; "
        f"_SB_LOG=$(mktemp /tmp/sb-lp-{safe_tag}.XXXXXX.log); "
        f"({cmd_q}) >\"$_SB_LOG\" 2>&1 & _SB_PID=$!; "
        f"{watcher_block}"
        f"sleep {live_s}; "
        f"if kill -0 \"$_SB_PID\" 2>/dev/null; then "
        f"  echo \"SB_LIVENESS_OK pid=$_SB_PID profile={profile['name']} after={live_s}s log=$_SB_LOG\"; "
        f"  wait \"$_SB_PID\"; _SB_RC=$?; {watcher_cleanup}exit \"$_SB_RC\"; "
        f"else "
        f"  wait \"$_SB_PID\"; _SB_RC=$?; {watcher_cleanup}"
        f"  if [ \"$_SB_RC\" -eq 0 ]; then "
        f"    echo \"SB_LIVENESS_EXITED_OK pid=$_SB_PID rc=0 profile={profile['name']} log=$_SB_LOG\"; exit 0; "
        f"  else "
        f"    echo \"SB_LIVENESS_INSTANT_CRASH pid=$_SB_PID rc=$_SB_RC profile={profile['name']} log=$_SB_LOG\" >&2; "
        f"    tail -n 25 \"$_SB_LOG\" >&2; exit \"$_SB_RC\"; "
        f"  fi; "
        f"fi"
    )


def preflight(store, project, profile_name, *, argv=(), env=None, verify_local_files=True,
              watch_children=None, fail_regex=None, raise_on_fail=True):
    """Fail-closed Host preflight against an immutable named launch profile BEFORE process spawn."""
    ensure_schema(store)
    prof = get_profile(store, project, profile_name)
    reasons = []
    if not prof["active"]:
        reasons.append(f"PROFILE_RETIRED: {prof['project']}/{prof['name']} retired ({prof['retired_reason']})")
    eff_watch = prof["watch_children"] if watch_children is None else bool(watch_children)
    eff_fail_rx = prof["fail_regex"] if fail_regex is None else str(fail_regex or "").strip()[:400]
    if eff_fail_rx:
        try:
            re.compile(eff_fail_rx)
        except re.error as e:
            reasons.append(f"INVALID_FAIL_REGEX: {eff_fail_rx!r} ({e})")

    caller_env = _norm_env(env)
    pinned_env = dict(prof["env"])
    merged_env = dict(pinned_env)
    for k, v in caller_env.items():
        if k in pinned_env and pinned_env[k] != v:
            reasons.append(
                f"PROFILE_ENV_CONFLICT: caller tried to override pinned {k}={pinned_env[k]!r} with {v!r}"
            )
        else:
            merged_env[k] = v

    for rk in prof["required_env_keys"]:
        if not str(merged_env.get(rk, "")).strip():
            reasons.append(f"MISSING_REQUIRED_ENV: {rk} is required by profile {prof['name']!r}")

    argv_list = [str(a) for a in (argv or ())]
    if argv_list:
        for rf in prof["required_flags"]:
            if not _flag_present(argv_list, rf):
                reasons.append(f"MISSING_REQUIRED_FLAG: {rf!r} missing from argv (profile {prof['name']!r})")

    if prof["forbid_globs"]:
        ghits = _detect_globs(argv_list, merged_env)
        if ghits:
            reasons.append(f"LAUNCH_GLOB_FORBIDDEN: dynamic glob/wildcard detected ({', '.join(ghits[:4])})")

    verified_artifacts = []
    for art in prof["required_artifacts"]:
        ap = art["path"]
        want_sha = art.get("sha256") or ""
        flag = art.get("flag") or ""
        if flag and argv_list:
            got_v = _flag_arg_value(argv_list, flag)
            if got_v is None:
                reasons.append(f"MISSING_ARTIFACT_FLAG: {flag} must be passed pointing to {ap}")
            elif got_v != ap:
                reasons.append(f"ARTIFACT_FLAG_MISMATCH: {flag}={got_v!r} != pinned {ap!r}")
        if verify_local_files:
            if not os.path.isfile(ap):
                reasons.append(f"ARTIFACT_MISSING: required file not found on disk: {ap}")
            else:
                actual_sha = _sha256_file(ap)
                if want_sha and not actual_sha.startswith(want_sha):
                    reasons.append(f"ARTIFACT_SHA_MISMATCH: {ap} has sha256={actual_sha[:16]}, expected prefix {want_sha}")
                else:
                    verified_artifacts.append({"path": ap, "sha256": actual_sha, "flag": flag})

    res = {
        "ok": len(reasons) == 0,
        "profile_id": prof["id"],
        "profile_name": prof["name"],
        "project": prof["project"],
        "profile_sha256": prof["profile_sha256"],
        "liveness_check_s": prof["liveness_check_s"],
        "watch_children": eff_watch,
        "fail_regex": eff_fail_rx,
        "merged_env": merged_env,
        "verified_artifacts": verified_artifacts,
        "reasons": reasons,
        "remote_shell": render_remote_shell(
            prof, merged_env, argv_list, watch_children=eff_watch, fail_regex=eff_fail_rx,
        ) if (argv_list and not reasons) else "",
    }
    if reasons and raise_on_fail:
        raise ValueError(
            f"LAUNCH_PROFILE_PREFLIGHT_FAIL [{prof['project']}/{prof['name']}]: " + "; ".join(reasons)
        )
    return res
