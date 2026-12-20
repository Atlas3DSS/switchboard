"""Switchboard Lead-Only Outside-Write PreToolUse guard (platform-wide invariant).

Enforces the owner's platform-wide invariant across ALL projects:
  - Only the project's lead may write outside the project's folder(s).
  - Non-lead agents may READ outside (when outside read is granted), but may NOT write
    outside — they must ask their project lead via `sb send <lead> "..."` first.

Reads live `hub.db` strictly read-only (`mode=ro`, <2 ms) using Python stdlib only.
Invoked on every Antigravity and Claude PreToolUse call via `bin/sb-pretool-guard`.
"""
import json
import os
import re
import shlex
import sqlite3
import time

DEFAULT_STATE = os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
LOG_PATH = os.path.join(DEFAULT_STATE, "outside-write-guard.jsonl")

READ_ONLY_TOOLS = frozenset({
    "read_file", "view_file", "list_dir", "find_by_name", "grep_search",
    "Read", "Glob", "Grep", "LS",
})
FILE_WRITE_TOOLS = frozenset({
    "write_file", "edit_file", "replace_file_content", "multi_replace_file_content",
    "Write", "Edit", "MultiEdit",
})
SHELL_TOOLS = frozenset({"run_command", "Bash"})

PATH_ARG_KEYS = ("Path", "TargetFile", "AbsolutePath", "file_path", "path")
ENV_PREFIX_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)+")
CD_CMD_RE = re.compile(r"^cd(?:\s+(--))?\s+['\"]?([^\s'\";|&]+)['\"]?$")
REDIR_RE = re.compile(r"(?:^|[\s;(&|])(?:\d+|&)?(>>|>\||>)\s*([^\s;&|<>]+)")
SCRIPT_WRITE_RE = re.compile(
    r"open\s*\([^\n)]*,\s*(?:mode\s*=\s*)?['\"][^\n'\"]*[wax+][^\n'\"]*['\"]"
    r"|\.(?:write_text|write_bytes|write|mkdir|unlink|rmdir|rename|replace)\s*\("
    r"|\b(?:os\.(?:remove|unlink|rename|replace|makedirs|mkdir|rmdir|chmod|chown|symlink|link)"
    r"|shutil\.(?:copy|copy2|copyfile|copytree|move|rmtree)"
    r"|fs\.(?:writeFile|writeFileSync|appendFile|appendFileSync|unlink|unlinkSync|rm|rmSync|rename|renameSync|mkdir|mkdirSync|copyFile|copyFileSync))\b"
)
QUOTED_OR_ABS_PATH_RE = re.compile(r"['\"]((?:/|~/|\.\./)[^'\"]+)['\"]|((?:/home/|/mnt/|/etc/|/var/|/opt/|/usr/)[^\s'\"`,;)]+)")
REL_WRITE_PATH_RE = re.compile(r"['\"]([^'\"/\s][^'\"]*)['\"]")

GIT_WRITE_SUBCMDS = frozenset({
    "add", "am", "apply", "checkout", "cherry-pick", "clean", "clone", "commit",
    "config", "init", "merge", "mv", "pull", "push", "rebase", "reset", "restore",
    "rm", "stash", "switch", "tag",
})
MUTATING_TARGET_ALL = frozenset({"rm", "unlink", "rmdir", "mkdir", "touch", "chmod", "chown", "truncate", "mv"})
MUTATING_DEST_ONLY = frozenset({"cp", "install", "rsync", "ln"})
DEV_SAFE = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _resolve_realpath(path, cwd=""):
    if not path:
        return ""
    p = os.path.expanduser(str(path).strip())
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.realpath(p)


def _is_under(path, root):
    if not path or not root:
        return False
    r = root.rstrip("/")
    if not r:
        return path.startswith("/")
    return path == r or path.startswith(r + "/")


def _split_segments(cmd):
    """Split a shell command into top-level segments on ;, &&, ||, |, or newline (respecting quotes)."""
    segs, cur = [], []
    q = None
    esc = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            cur.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and q != "'":
            cur.append(ch)
            esc = True
            i += 1
            continue
        if ch in ("'", '"'):
            if q is None:
                q = ch
            elif q == ch:
                q = None
            cur.append(ch)
            i += 1
            continue
        if q is None:
            if cmd[i:i + 2] in ("&&", "||"):
                segs.append("".join(cur))
                cur = []
                i += 2
                continue
            if ch in (";", "|", "\n"):
                segs.append("".join(cur))
                cur = []
                i += 1
                continue
        cur.append(ch)
        i += 1
    if cur:
        segs.append("".join(cur))
    return [s.strip() for s in segs if s.strip()]


def _extract_redirections(seg):
    """Extract filesystem redirect targets outside single/double quotes (ignoring fd dups like 2>&1)."""
    # Mask quoted strings so '>' inside quotes is not mistaken for shell redirection
    masked = []
    q = None
    esc = False
    for ch in seg:
        if esc:
            masked.append(" ")
            esc = False
            continue
        if ch == "\\" and q != "'":
            masked.append(" ")
            esc = True
            continue
        if ch in ("'", '"'):
            if q is None:
                q = ch
            elif q == ch:
                q = None
            masked.append(ch)
            continue
        masked.append(" " if q is not None else ch)
    clean_seg = "".join(masked)
    targets = []
    for m in REDIR_RE.finditer(clean_seg):
        # Grab raw target from original segment at the same span to preserve quoted paths
        start, end = m.span(2)
        raw = seg[start:end].strip().strip("'\"")
        if not raw or raw.startswith("&"):
            continue
        targets.append(raw)
    return targets


def _strip_redirections(seg):
    """Remove top-level redirection operators and their targets for command-arg parsing."""
    # Simple pass: replace outside-quote redirections with spaces
    out = list(seg)
    masked = []
    q = None
    esc = False
    for ch in seg:
        if esc:
            masked.append(" ")
            esc = False
            continue
        if ch == "\\" and q != "'":
            masked.append(" ")
            esc = True
            continue
        if ch in ("'", '"'):
            q = ch if q is None else (None if q == ch else q)
            masked.append(ch)
            continue
        masked.append(" " if q is not None else ch)
    for m in REDIR_RE.finditer("".join(masked)):
        s, e = m.span()
        # keep leading whitespace separator
        while s < e and seg[s].isspace():
            s += 1
        for k in range(s, e):
            out[k] = " "
    return "".join(out).strip()


def _safe_split(s):
    try:
        return shlex.split(s)
    except ValueError:
        return s.split()


def _usable_agent(a):
    return (not a.get("gone") and a.get("provider") != "shell"
            and a.get("role") not in ("desk", "helper")
            and a.get("mode") != "observed" and not a.get("ghost"))


def _resolve_lead_from_db(con, pid):
    """Resolve authoritative project lead for `pid` matching Hub.lead_of() precedence."""
    if not pid:
        return None
    p = con.execute("SELECT id, lead FROM projects WHERE id=?", (pid,)).fetchone()
    rows = [dict(r) for r in con.execute(
        "SELECT id, project, provider, model, mode, role, gone, ghost, paused, last_activity, created_at "
        "FROM agents WHERE project=? AND gone=0",
        (pid,),
    )]
    by_id = {a["id"]: a for a in rows}
    if p and p["lead"] and p["lead"] in by_id:
        return p["lead"]
    srow = con.execute("SELECT value FROM settings WHERE key='nodes'").fetchone()
    stored = {}
    if srow and srow["value"]:
        try:
            stored = (json.loads(srow["value"]) or {}).get(pid) or {}
        except ValueError:
            stored = {}
    s_lead = (stored.get("lead") or {}).get("agent") if isinstance(stored.get("lead"), dict) else None
    if s_lead and s_lead in by_id and _usable_agent(by_id[s_lead]):
        return s_lead
    mine = [a for a in rows if _usable_agent(a)]
    if not mine:
        return None
    held = set(stored.get("_reserve") or ())
    mine = [a for a in mine if a["id"] not in held] or mine
    opus = [a for a in mine if "opus" in (a.get("model") or "").lower()]
    if opus:
        return max(opus, key=lambda a: (a.get("last_activity") or "", a.get("created_at") or ""))["id"]

    def _cls(a):
        m = (a.get("model") or "").lower()
        if "fable" in m or "mythos" in m:
            return 3
        if "opus" in m:
            return 3
        if "sonnet" in m:
            return 2
        if "haiku" in m:
            return 1
        return 3 if a.get("provider") != "claude" else 0

    return max(
        mine,
        key=lambda a: (not a.get("paused"), _cls(a), a.get("last_activity") or "", a.get("created_at") or ""),
    )["id"]


def _cli_internal_roots():
    """Safe ephemeral / CLI-internal roots that non-lead agents may write (never another project or config)."""
    roots = ["/tmp", "/var/tmp"]
    home = os.path.realpath(os.path.expanduser("~"))
    roots.append(os.path.join(home, ".gemini", "antigravity-cli", "brain"))
    try:
        for name in os.listdir(home):
            if name.startswith(".agy-"):
                roots.append(os.path.join(home, name, ".gemini", "antigravity-cli", "brain"))
    except OSError:
        pass
    return [os.path.realpath(r) for r in roots]


def _is_claude_memory_path(path):
    """Allow Claude Code's own auto-memory folder (~/.claude*/projects/<slug>/memory/**)."""
    home = os.path.realpath(os.path.expanduser("~"))
    if not path.startswith(home + "/.claude"):
        return False
    parts = path[len(home) + 1:].split("/")
    return len(parts) >= 4 and parts[0].startswith(".claude") and parts[1] == "projects" and parts[3] == "memory"


def query_agent_policy(aid, db_path=None):
    """Read-only lookup of an agent's project, lead, and allowed writable roots from `hub.db`."""
    if not aid or aid in ("owner", "system"):
        return None
    db = db_path or os.path.join(
        os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard")),
        "hub.db",
    )
    if not os.path.exists(db):
        return None
    con = None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        con.row_factory = sqlite3.Row
        a = con.execute(
            "SELECT id, project, cwd, gone, mode, role, ghost FROM agents WHERE id=?",
            (aid,),
        ).fetchone()
        if not a or a["gone"] or a["mode"] == "observed":
            return None
        pid = a["project"]
        if not pid:
            return None
        lead = _resolve_lead_from_db(con, pid)
        is_lead = bool(not lead or lead == aid)
        roots = []
        if a["cwd"]:
            roots.append(os.path.realpath(os.path.expanduser(a["cwd"])))
        prow = con.execute("SELECT match FROM projects WHERE id=?", (pid,)).fetchone()
        if prow and prow["match"]:
            try:
                match = json.loads(prow["match"]) or {}
                for d in (match.get("cwd") or ()):
                    if d:
                        roots.append(os.path.realpath(os.path.expanduser(str(d))))
            except ValueError:
                pass
        # Preserve order, drop duplicates, never allow filesystem root or bare $HOME as a project root
        home = os.path.realpath(os.path.expanduser("~"))
        proj_roots = []
        for r in roots:
            if r in ("/", home) or r in proj_roots:
                continue
            proj_roots.append(r)
        return {
            "agent": aid,
            "project": pid,
            "lead": lead,
            "is_lead": is_lead,
            "project_roots": proj_roots,
            "internal_roots": _cli_internal_roots(),
            "db_path": db,
        }
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _other_project_roots(policy):
    """Lazily load other projects' folders only when a candidate path lands under /tmp or /var/tmp."""
    if "other_project_roots" in policy:
        return policy["other_project_roots"]
    db = policy.get("db_path")
    other_roots = []
    if db and os.path.exists(db):
        home = os.path.realpath(os.path.expanduser("~"))
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
            for (raw_m,) in con.execute("SELECT match FROM projects WHERE id!=? AND match IS NOT NULL", (policy["project"],)):
                try:
                    om = json.loads(raw_m) or {}
                    for d in (om.get("cwd") or ()):
                        if not d:
                            continue
                        rd = os.path.realpath(os.path.expanduser(str(d)))
                        if rd in ("/", home) or rd in other_roots or any(_is_under(rd, pr) for pr in policy["project_roots"]):
                            continue
                        other_roots.append(rd)
                except ValueError:
                    pass
        except sqlite3.Error:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    policy["other_project_roots"] = other_roots
    return other_roots


def _allowed_write(path, policy):
    if not path:
        return True
    if path in DEV_SAFE:
        return True
    if _is_claude_memory_path(path):
        return True
    for r in policy["project_roots"]:
        if _is_under(path, r):
            return True
    if _is_under(path, "/tmp") or _is_under(path, "/var/tmp"):
        for r in _other_project_roots(policy):
            if _is_under(path, r):
                return False
    for r in policy["internal_roots"]:
        if _is_under(path, r):
            return True
    return False


def _deny_msg(policy, target_desc):
    lead = policy["lead"] or "your project lead"
    pid = policy["project"]
    roots = ", ".join(policy["project_roots"]) or "(project folder)"
    return (
        f"BLOCKED BY SWITCHBOARD LEAD-ONLY OUTSIDE-WRITE GUARD: Only your project's lead ({lead}) may write "
        f"outside project '{pid}' (blocked target: {target_desc}). "
        f"You may READ outside files, but you may NOT write outside your project folder ({roots}). "
        f"Ask your project lead first via: sb send {lead} \"...\""
    )


def _check_shell_segment(seg, cur_cwd, policy):
    """Return a denial string if shell segment `seg` attempts to write outside `policy`'s allowed roots."""
    # 1. Check shell output redirections BEFORE any command prefix exemptions (e.g. `echo x > /outside/file`)
    for rtarget in _extract_redirections(seg):
        rp = _resolve_realpath(rtarget, cur_cwd)
        if not _allowed_write(rp, policy):
            return _deny_msg(policy, rp)

    clean = _strip_redirections(seg)
    clean = ENV_PREFIX_RE.sub("", clean).strip()
    if not clean:
        return None

    # `sb` CLI enforces its own hub-side lead-only cross-project write rules
    if clean == "sb" or clean.startswith("sb "):
        return None

    toks = _safe_split(clean)
    if not toks:
        return None
    cmd = os.path.basename(toks[0])
    args = toks[1:]

    if cmd in ("echo", "printf", "true", "false", "pwd", "ls", "cat", "head", "tail", "wc", "stat",
               "file", "grep", "rg", "ag", "find", "fd", "du", "df", "ps", "lsof", "journalctl",
               "sha256sum", "md5sum", "readlink", "realpath", "test", "[", "diff", "cmp", "strings"):
        return None

    # 2. tee [-a] FILE...
    if cmd == "tee":
        for a in args:
            if a.startswith("-") or a == "-":
                continue
            rp = _resolve_realpath(a, cur_cwd)
            if not _allowed_write(rp, policy):
                return _deny_msg(policy, rp)
        return None

    # 3. Commands where every path operand is mutated (rm, mv, mkdir, touch, chmod, chown, truncate, rmdir, unlink)
    if cmd in MUTATING_TARGET_ALL:
        t_dir = None
        paths = []
        i = 0
        end_opts = False
        while i < len(args):
            a = args[i]
            if not end_opts and a == "--":
                end_opts = True
                i += 1
                continue
            if not end_opts and a in ("-t", "--target-directory") and i + 1 < len(args):
                t_dir = args[i + 1]
                i += 2
                continue
            if not end_opts and a.startswith("--target-directory="):
                t_dir = a.split("=", 1)[1]
                i += 1
                continue
            if not end_opts and a.startswith("-") and a != "-":
                # Skip value arg for flags that take one (-m MODE, -s SIZE, -d DATE, -r REF)
                if a in ("-m", "-s", "-d", "-r", "--mode", "--size", "--reference") and i + 1 < len(args):
                    i += 2
                    continue
                i += 1
                continue
            paths.append(a)
            i += 1
        # chmod/chown first positional arg is mode/owner, not a file path
        if cmd in ("chmod", "chown") and paths:
            paths = paths[1:]
        if t_dir:
            paths.append(t_dir)
        for p in paths:
            rp = _resolve_realpath(p, cur_cwd)
            if not _allowed_write(rp, policy):
                return _deny_msg(policy, rp)
        return None

    # 4. Commands that read source(s) and write ONLY destination (cp, install, rsync, ln)
    if cmd in MUTATING_DEST_ONLY:
        t_dir = None
        paths = []
        i = 0
        end_opts = False
        while i < len(args):
            a = args[i]
            if not end_opts and a == "--":
                end_opts = True
                i += 1
                continue
            if not end_opts and a in ("-t", "--target-directory") and i + 1 < len(args):
                t_dir = args[i + 1]
                i += 2
                continue
            if not end_opts and a.startswith("--target-directory="):
                t_dir = a.split("=", 1)[1]
                i += 1
                continue
            if not end_opts and a.startswith("-") and a != "-":
                if a in ("-m", "-o", "-g", "-e", "--exclude", "--include", "--rsh") and i + 1 < len(args):
                    i += 2
                    continue
                i += 1
                continue
            paths.append(a)
            i += 1
        dest = t_dir or (paths[-1] if len(paths) >= 2 else (cur_cwd if len(paths) == 1 else ""))
        if dest:
            # Remote rsync target host:path is outside the project
            if cmd == "rsync" and ":" in dest and not dest.startswith("/"):
                return _deny_msg(policy, dest)
            rp = _resolve_realpath(dest, cur_cwd)
            if not _allowed_write(rp, policy):
                return _deny_msg(policy, rp)
        return None

    # 5. dd of=PATH
    if cmd == "dd":
        for a in args:
            if a.startswith("of="):
                rp = _resolve_realpath(a[3:], cur_cwd)
                if not _allowed_write(rp, policy):
                    return _deny_msg(policy, rp)
        return None

    # 6. sed -i / perl -i / patch
    if cmd == "sed":
        inplace = any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args)
        if inplace:
            # Check all non-flag args after script/expressions that look like file paths
            i = 0
            saw_script = False
            while i < len(args):
                a = args[i]
                if a in ("-e", "-f") and i + 1 < len(args):
                    saw_script = True
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                if not saw_script:
                    saw_script = True
                    i += 1
                    continue
                rp = _resolve_realpath(a, cur_cwd)
                if not _allowed_write(rp, policy):
                    return _deny_msg(policy, rp)
                i += 1
        return None

    if cmd == "patch":
        target_dir = cur_cwd
        i = 0
        while i < len(args):
            if args[i] in ("-d", "--directory") and i + 1 < len(args):
                target_dir = _resolve_realpath(args[i + 1], cur_cwd)
                i += 2
                continue
            if args[i].startswith("--directory="):
                target_dir = _resolve_realpath(args[i].split("=", 1)[1], cur_cwd)
            i += 1
        if not _allowed_write(_resolve_realpath(target_dir, cur_cwd), policy):
            return _deny_msg(policy, target_dir)
        return None

    # 7. tar extract / unzip
    if cmd == "tar":
        is_extract = any(a in ("-x", "--extract") or (not a.startswith("--") and "x" in a.lstrip("-")) for a in args[:2])
        if is_extract:
            target_dir = cur_cwd
            for i, a in enumerate(args):
                if a in ("-C", "--directory") and i + 1 < len(args):
                    target_dir = _resolve_realpath(args[i + 1], cur_cwd)
                elif a.startswith("--directory="):
                    target_dir = _resolve_realpath(a.split("=", 1)[1], cur_cwd)
            if not _allowed_write(_resolve_realpath(target_dir, cur_cwd), policy):
                return _deny_msg(policy, target_dir)
        return None

    if cmd == "unzip":
        target_dir = cur_cwd
        for i, a in enumerate(args):
            if a == "-d" and i + 1 < len(args):
                target_dir = _resolve_realpath(args[i + 1], cur_cwd)
        if not _allowed_write(_resolve_realpath(target_dir, cur_cwd), policy):
            return _deny_msg(policy, target_dir)
        return None

    # 8. git mutating subcommands (read-only git status/log/diff/show outside project stays allowed)
    if cmd == "git":
        repo_dir = cur_cwd
        subcmd = None
        sub_args = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-C" and i + 1 < len(args):
                repo_dir = _resolve_realpath(args[i + 1], repo_dir)
                i += 2
                continue
            if a.startswith("-c") or a in ("--git-dir", "--work-tree"):
                i += 2 if a in ("-c", "--git-dir", "--work-tree") else 1
                continue
            if a.startswith("-"):
                i += 1
                continue
            subcmd = a
            sub_args = args[i + 1:]
            break
        mutating_branch = subcmd == "branch" and any(x in ("-d", "-D", "-m", "-M", "-c", "-C") for x in sub_args)
        if subcmd in GIT_WRITE_SUBCMDS or mutating_branch:
            if not _allowed_write(_resolve_realpath(repo_dir, cur_cwd), policy):
                return _deny_msg(policy, f"git {subcmd} in {repo_dir}")
        return None

    # 9. Inline script interpreters writing to outside paths (python/node/perl/ruby)
    if cmd in ("python", "python3", "node", "perl", "ruby") or cmd.startswith("python3."):
        if cmd == "perl" and any(a == "-i" or a.startswith("-i") for a in args):
            # perl -pi -e ... FILES
            if not _allowed_write(_resolve_realpath(cur_cwd, cur_cwd), policy):
                return _deny_msg(policy, cur_cwd)
        if SCRIPT_WRITE_RE.search(clean):
            found_any_abs = False
            for m in QUOTED_OR_ABS_PATH_RE.finditer(clean):
                raw_p = m.group(1) or m.group(2)
                if not raw_p:
                    continue
                found_any_abs = True
                rp = _resolve_realpath(raw_p, cur_cwd)
                if not _allowed_write(rp, policy):
                    return _deny_msg(policy, rp)
            # If script writes relative paths while cwd is already outside project roots, block it
            if not _allowed_write(_resolve_realpath(cur_cwd, cur_cwd), policy):
                if not found_any_abs or REL_WRITE_PATH_RE.search(clean):
                    return _deny_msg(policy, cur_cwd)
        return None

    return None


def _log_block(policy, tool_name, reason, snippet):
    try:
        log_path = os.path.join(
            os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard")),
            "outside-write-guard.jsonl",
        )
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "agent": policy["agent"],
            "project": policy["project"],
            "lead": policy["lead"],
            "tool": tool_name,
            "snippet": (snippet or "")[:240],
            "reason": reason[:240],
        }
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def check_tool(tool_name, args, cwd="", *, agent_id=None, db_path=None, log=True):
    """Return a denial string if a non-lead agent attempts to write outside its project, else None."""
    if tool_name in READ_ONLY_TOOLS:
        return None
    if tool_name not in FILE_WRITE_TOOLS and tool_name not in SHELL_TOOLS:
        return None
    aid = (agent_id if agent_id is not None else os.environ.get("SB_AGENT", "")).strip()
    if not aid or aid in ("owner", "system"):
        return None
    policy = query_agent_policy(aid, db_path=db_path)
    if not policy or policy["is_lead"]:
        return None
    if not policy["project_roots"]:
        return None

    if not isinstance(args, dict):
        args = {}
    cwd_norm = _resolve_realpath(cwd, "") if cwd else policy["project_roots"][0]

    reason = None
    snippet = ""
    if tool_name in FILE_WRITE_TOOLS:
        for k in PATH_ARG_KEYS:
            v = args.get(k)
            if not isinstance(v, str) or not v.strip():
                continue
            rp = _resolve_realpath(v, cwd_norm)
            if not _allowed_write(rp, policy):
                reason = _deny_msg(policy, rp)
                snippet = rp
                break
    elif tool_name in SHELL_TOOLS:
        cmd = args.get("CommandLine") if "CommandLine" in args else args.get("command")
        if isinstance(cmd, str) and cmd.strip():
            cur_cwd = cwd_norm
            for seg in _split_segments(cmd):
                clean = ENV_PREFIX_RE.sub("", seg).strip()
                if not clean:
                    continue
                m_cd = CD_CMD_RE.match(clean)
                if m_cd:
                    cur_cwd = _resolve_realpath(m_cd.group(2), cur_cwd)
                    continue
                reason = _check_shell_segment(seg, cur_cwd, policy)
                if reason:
                    snippet = seg
                    break

    if reason and log:
        _log_block(policy, tool_name, reason, snippet)
    return reason
