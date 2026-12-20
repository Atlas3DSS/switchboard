"""Switchboard PreToolUse hard lock blocking ad-hoc internal subagent/swarm/workflow spawns (agents spawn strictly BY Switchboard).

Enforcement layers (fail-closed, zero self-trust, pure stdlib, <2 ms):
1. PreToolUse hook (`bin/sb-pretool-guard`, wired into Antigravity `hooks.json` across all accounts + Claude Code
   `settings.json`): denies `invoke_subagent`, `define_subagent`, `run_workflow`, `swarm` (add/spawn),
   and Claude `Agent`/`Task`/`Subagent`/`TeamCreate` BEFORE execution, while still allowing `manage_subagents`
   (list/kill) and `send_message` so pre-existing subagents can be cleanly shut down.
2. Shell bypass lock: denies direct ad-hoc CLI subagent spawning in `run_command`/`Bash` (`agy -p`, `claude -p`,
   `codex exec`) while keeping `sb ...`, read-only CLI inspection (`--help`, `usage`, `models`, `login`),
   and unit tests (`unittest`/`pytest`) working cleanly.
3. Live Pre-LLM NLP classification (`switchboard/nlp_router.py`) runs on every blocked prompt AND on every
   Switchboard-side `POST /api/spawn`, `POST /api/sweeps`, `POST /api/helpers` call so trivial/micro-edge
   audit loops, compute-only tasks, and cross-silo duplicates are routed deterministically in <2 ms.
4. Owner-only policy control (`POST /api/subagent-lock`, strictly `_OWNER_ONLY_NEVER_AGENT` in `barrier.py`):
   no agent (not even `switchboard` maintainers) can disable the lock or exempt itself.
"""
import json
import os
import re
import sqlite3
import time

from . import nlp_router

SETTING_KEY = "subagent_lock"
DEFAULT_STATE = os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
LOG_PATH = os.path.join(DEFAULT_STATE, "subagent-guard.jsonl")

DEFAULTS = {
    "enabled": True,
    "block_shell_cli_spawn": True,
    "nlp_gate_enabled": True,
    "exempt_agents": [],
    "exempt_projects": [],
    "max_active_workers": 4,
    "max_timeout_s": 1800,
}

# Internal subagent / workflow / team-spawn tools forbidden when subagent_lock is active.
# Explicitly excludes `manage_subagents` and `send_message` so agents can list/kill legacy subagents.
BLOCKED_SUBAGENT_TOOLS = frozenset({
    "invoke_subagent",
    "define_subagent",
    "run_workflow",
    "Agent",
    "Task",
    "Subagent",
    "dispatch_agent",
    "TeamCreate",
})
SWARM_TOOL = "swarm"
SWARM_ALLOWED_ACTIONS = frozenset({"status", "models", "kill"})
SUBAGENT_TOOL_RX = re.compile(r"^(?:invoke|spawn|create|launch|start|define)_?subagent$", re.I)

SHELL_TOOLS = frozenset({"run_command", "Bash"})

# Direct ad-hoc CLI spawning inside shell (`agy -p`, `claude -p`, `codex exec`) bypassing `sb spawn`.
_ENV_PREFIX_RX = re.compile(r"^(?:(?:env\s+(?:-[^\s]+\s+)*)?(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)*)")
_DIRECT_CLI_SPAWN_RX = re.compile(
    r"^(?:(?:/[^\s]+/)?(?:agy|antigravity)\s+(?:.*?\s)?(?:-p|--print|--prompt(?:-interactive)?|-i)(?=\s|$)"
    r"|(?:/[^\s]+/)?claude\s+(?:.*?\s)?(?:-p|--print)(?=\s|$)"
    r"|(?:/[^\s]+/)?codex\s+(?:exec|run)\b)",
    re.I,
)
_SAFE_CLI_ADMIN_RX = re.compile(
    r"^(?:/[^\s]+/)?(?:agy|antigravity|claude|codex)\s+(?:--help|-h|--version|help|login|logout|usage|models|"
    r"conversations|mcp|plugin|plugins|server|update|changelog|agent|agents)\b"
    r"|^(?:/[^\s]+/)?(?:agy|antigravity)\s+-p\s+['\"]?/(?:usage|models|status)['\"]?\s*$",
    re.I,
)
_SAFE_WRAPPER_RX = re.compile(
    r"^(?:sb\s+|python3?\s+(?:-[A-Za-z]+\s+)*(?:-m\s+(?:unittest|pytest|py_compile)|tests?/|scripts/test_)|"
    r"pytest\b|grep\b|rg\b|echo\b|printf\b|git\b|cat\b|sed\b|awk\b|head\b|tail\b)",
    re.I,
)


def _store(hub_or_store):
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def _normalize_policy(raw):
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        if "enabled" in raw:
            cfg["enabled"] = bool(raw["enabled"])
        if "block_shell_cli_spawn" in raw:
            cfg["block_shell_cli_spawn"] = bool(raw["block_shell_cli_spawn"])
        if "nlp_gate_enabled" in raw:
            cfg["nlp_gate_enabled"] = bool(raw["nlp_gate_enabled"])
        if isinstance(raw.get("exempt_agents"), list):
            cfg["exempt_agents"] = sorted({str(x).strip() for x in raw["exempt_agents"] if str(x).strip()})
        if isinstance(raw.get("exempt_projects"), list):
            cfg["exempt_projects"] = sorted({str(x).strip() for x in raw["exempt_projects"] if str(x).strip()})
        if raw.get("max_active_workers") is not None:
            cfg["max_active_workers"] = max(1, min(int(raw["max_active_workers"]), 32))
        if raw.get("max_timeout_s") is not None:
            cfg["max_timeout_s"] = max(60, min(int(raw["max_timeout_s"]), 3600))
    return cfg


def get_policy(hub_or_store):
    """Return active subagent-lock policy from hub SQLite store (defaults fail-closed: enabled=True)."""
    s = _store(hub_or_store)
    return _normalize_policy(s.setting(SETTING_KEY, None))


def set_policy(hub_or_store, patch, *, actor="owner"):
    """Owner-only: update Switchboard subagent-lock policy."""
    if actor != "owner":
        raise PermissionError("subagent-lock policy changes are strictly owner-only")
    if not isinstance(patch, dict):
        raise ValueError("policy patch must be a JSON object")
    s = _store(hub_or_store)
    cur = get_policy(s)
    for k in ("enabled", "block_shell_cli_spawn", "nlp_gate_enabled"):
        if k in patch and patch[k] is not None:
            cur[k] = bool(patch[k])
    if "max_active_workers" in patch and patch["max_active_workers"] is not None:
        cur["max_active_workers"] = max(1, min(int(patch["max_active_workers"]), 32))
    if "max_timeout_s" in patch and patch["max_timeout_s"] is not None:
        cur["max_timeout_s"] = max(60, min(int(patch["max_timeout_s"]), 3600))
    if "exempt_agents" in patch and isinstance(patch["exempt_agents"], list):
        cur["exempt_agents"] = sorted({str(x).strip() for x in patch["exempt_agents"] if str(x).strip()})
    if "exempt_projects" in patch and isinstance(patch["exempt_projects"], list):
        cur["exempt_projects"] = sorted({str(x).strip() for x in patch["exempt_projects"] if str(x).strip()})
    for key, op in (("exempt_agent_add", "add"), ("exempt_agent_remove", "rm")):
        vals = patch.get(key)
        if vals:
            items = vals if isinstance(vals, list) else [vals]
            s_cur = set(cur["exempt_agents"])
            for v in items:
                if op == "add":
                    s_cur.add(str(v).strip())
                else:
                    s_cur.discard(str(v).strip())
            cur["exempt_agents"] = sorted(x for x in s_cur if x)
    for key, op in (("exempt_project_add", "add"), ("exempt_project_remove", "rm")):
        vals = patch.get(key)
        if vals:
            items = vals if isinstance(vals, list) else [vals]
            s_cur = set(cur["exempt_projects"])
            for v in items:
                if op == "add":
                    s_cur.add(str(v).strip())
                else:
                    s_cur.discard(str(v).strip())
            cur["exempt_projects"] = sorted(x for x in s_cur if x)
    norm = _normalize_policy(cur)
    s.set_setting(SETTING_KEY, norm)
    s.event("owner", "system", f"subagent_lock policy updated: enabled={norm['enabled']} nlp_gate={norm['nlp_gate_enabled']} max_workers={norm['max_active_workers']} max_timeout_s={norm['max_timeout_s']}")
    return norm


def _read_db_policy_and_agent(agent_id, state_dir=None):
    """Read-only SQLite lookup (<1.5 ms) for PreToolUse hooks: returns `(policy, project_name)`."""
    sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
    db_path = os.path.join(sdir, "hub.db")
    if not os.path.exists(db_path):
        return dict(DEFAULTS), ""
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT value FROM settings WHERE key=?", (SETTING_KEY,)).fetchone()
        raw = json.loads(row["value"]) if (row and row["value"]) else None
        pol = _normalize_policy(raw)
        proj = ""
        if agent_id:
            arow = con.execute("SELECT project FROM agents WHERE id=?", (agent_id,)).fetchone()
            if arow and arow["project"]:
                proj = str(arow["project"]).strip()
        return pol, proj
    except Exception:
        return dict(DEFAULTS), ""
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _split_shell_segments(cmd):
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


def _log_block(agent, project, tool_name, reason, nlp_res=None, state_dir=None):
    try:
        sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
        lpath = os.path.join(sdir, "subagent-guard.jsonl")
        os.makedirs(os.path.dirname(lpath), exist_ok=True)
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "agent": agent or None,
            "project": project or None,
            "tool": tool_name,
            "decision": (nlp_res or {}).get("decision"),
            "nlp_receipt": (nlp_res or {}).get("receipt_id"),
            "matched_rules": (nlp_res or {}).get("matched_rules") or [],
            "reason": (reason or "")[:260],
        }
        with open(lpath, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def recent_blocks(limit=25, state_dir=None):
    """Return newest `limit` recorded subagent-lock denials from `subagent-guard.jsonl`."""
    sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
    lpath = os.path.join(sdir, "subagent-guard.jsonl")
    if not os.path.isfile(lpath):
        return []
    out = []
    try:
        with open(lpath, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-max(1, min(int(limit or 25), 200)):]


def _extract_prompt_and_role(tool_name, args):
    if not isinstance(args, dict):
        return "", ""
    prompt = str(
        args.get("Prompt") or args.get("prompt") or args.get("brief")
        or args.get("Description") or args.get("description") or args.get("Script") or ""
    )
    role = str(args.get("Role") or args.get("role") or args.get("name") or args.get("subagent_type") or "")
    return prompt, role


def _format_denial(tool_name, nlp_res, pol):
    dec = (nlp_res or {}).get("decision") or "ALLOW_SB_SPAWN"
    rec = (nlp_res or {}).get("recommended_action") or ""
    rid = (nlp_res or {}).get("receipt_id") or ""
    rules = ",".join((nlp_res or {}).get("matched_rules") or [])
    spans = ", ".join((nlp_res or {}).get("matched_spans") or [])
    if dec == "BLOCK_TRIVIAL_LOOP":
        return (
            f"BLOCKED BY SWITCHBOARD SUBAGENT LOCK + PRE-LLM NLP MONKEY-BOUND FILTER ({rid}, {rules}): "
            f"Internal `{tool_name}` is disabled (agents are spawned strictly BY Switchboard). "
            f"Matched [{spans}] with zero affirmative CRIT/real defect -> {rec}."
        )
    if dec == "ROUTE_TO_SB_RUN":
        return (
            f"BLOCKED BY SWITCHBOARD SUBAGENT LOCK + PRE-LLM NLP ROUTER ({rid}, {rules}): "
            f"Internal `{tool_name}` is disabled. Deterministic compute/script task detected [{spans}] -> "
            "run directly via `sb run` or `sb queue add`, not an LLM subagent."
        )
    if dec == "ROUTE_TO_SILO":
        tgt = (nlp_res or {}).get("target_project") or "?"
        lead = (nlp_res or {}).get("target_lead") or tgt
        return (
            f"BLOCKED BY SWITCHBOARD SUBAGENT LOCK + PRE-LLM NLP SILO ROUTER ({rid}, {rules}): "
            f"Internal `{tool_name}` is disabled. Task maps to silo `{tgt}` (lead `{lead}`, matched [{spans}]) -> "
            f"coordinate via `sb send {tgt} '...'` instead of spawning a duplicate subagent."
        )
    cap_s = int(pol.get("max_timeout_s") or 1800)
    return (
        f"BLOCKED BY SWITCHBOARD SUBAGENT LOCK ({rid}): Internal `{tool_name}` is disabled — "
        "all agent spawning/routing is governed deterministically BY Switchboard (quota, OOFDA, NLP triviality gate, "
        f"concurrency cap={pol.get('max_active_workers', 4)}, timeout<={cap_s}s). "
        "Use Switchboard instead: `sb spawn ...`, `sb sweep ...`, `sb run ...`, `sb queue add ...`, or `sb helper ...` "
        "(you may still use `manage_subagents` to list/kill legacy subagents)."
    )


def check_tool(tool_name, args, *, cwd="", agent_id=None, state_dir=None):
    """PreToolUse check: return denial reason string if tool attempts ad-hoc subagent/CLI spawn, else None."""
    tname = str(tool_name or "").strip()
    if not tname:
        return None
    aid = agent_id if agent_id is not None else os.environ.get("SB_AGENT", "").strip()
    # Human raw shell opened in Switchboard runs with SB_AGENT=owner (never locked out of their own shell).
    if aid == "owner":
        return None
    # Fast-path unrelated tools before touching SQLite.
    is_subagent_tool = (
        tname in BLOCKED_SUBAGENT_TOOLS
        or tname == SWARM_TOOL
        or bool(SUBAGENT_TOOL_RX.match(tname))
    )
    is_shell_tool = tname in SHELL_TOOLS
    if not is_subagent_tool and not is_shell_tool:
        return None

    pol, proj = _read_db_policy_and_agent(aid, state_dir=state_dir)
    if not pol.get("enabled", True):
        return None
    if aid and aid in set(pol.get("exempt_agents") or ()):
        return None
    if proj and proj in set(pol.get("exempt_projects") or ()):
        return None

    if is_subagent_tool:
        if tname == SWARM_TOOL:
            act = str((args or {}).get("action") or "").strip().lower() if isinstance(args, dict) else ""
            if act in SWARM_ALLOWED_ACTIONS:
                return None
        prompt, role = _extract_prompt_and_role(tname, args)
        nlp_res = nlp_router.classify_spawn(
            prompt, role=role, project=proj,
            max_active_workers=pol.get("max_active_workers", 4),
            max_timeout_s=pol.get("max_timeout_s", 1800),
        )
        reason = _format_denial(tname, nlp_res, pol)
        _log_block(aid, proj, tname, reason, nlp_res=nlp_res, state_dir=state_dir)
        return reason

    if is_shell_tool and pol.get("block_shell_cli_spawn", True):
        if not isinstance(args, dict):
            return None
        cmd = args.get("CommandLine") if "CommandLine" in args else args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        # Ultra-fast skip unless command mentions agy/antigravity/claude/codex.
        low_cmd = cmd.lower()
        if not any(tok in low_cmd for tok in ("agy", "antigravity", "claude", "codex")):
            return None
        for seg in _split_shell_segments(cmd):
            clean = _ENV_PREFIX_RX.sub("", seg).strip()
            if not clean:
                continue
            if _SAFE_WRAPPER_RX.match(clean) or _SAFE_CLI_ADMIN_RX.match(clean):
                continue
            if _DIRECT_CLI_SPAWN_RX.match(clean):
                nlp_res = nlp_router.classify_spawn(
                    clean, role="shell_cli_spawn", project=proj,
                    max_active_workers=pol.get("max_active_workers", 4),
                    max_timeout_s=pol.get("max_timeout_s", 1800),
                )
                reason = (
                    f"BLOCKED BY SWITCHBOARD SUBAGENT LOCK ({nlp_res['receipt_id']}): "
                    "Direct ad-hoc CLI agent spawning (`agy -p` / `claude -p` / `codex exec`) inside shell is blocked. "
                    "Spawn workers strictly BY Switchboard (`sb spawn`, `sb sweep`, or `sb helper`) "
                    "so quota, OOFDA, NLP triviality gates, and timeouts are host-enforced."
                )
                _log_block(aid, proj, tname, reason, nlp_res=nlp_res, state_dir=state_dir)
                return reason
    return None


def active_worker_count(hub_or_store, project):
    """Count live Switchboard-governed ephemeral workers/sweeps/helpers currently running for `project`."""
    count = 0
    s = _store(hub_or_store)
    try:
        rows = s.q(
            "SELECT h.id FROM helpers h LEFT JOIN agents a ON a.id=h.parent "
            "WHERE h.state IN ('running','starting','queued') AND a.project=?",
            (project,),
        )
        count += len(rows)
    except Exception:
        pass
    try:
        sweeps_mgr = getattr(hub_or_store, "sweeps", None)
        if sweeps_mgr is not None:
            for sw in sweeps_mgr.list_sweeps(project=project):
                if sw.get("state") in ("running", "queued"):
                    count += max(1, int(sw.get("running_tasks") or 1))
    except Exception:
        pass
    return count


def gate_hub_spawn(hub, project, prompt, *, role="", actor="owner", is_owner=False, provider=None,
                   blind=None, timeout_s=None, kind="spawn"):
    """Hub-side deterministic NLP & concurrency/timeout gate for `POST /api/spawn`, `/api/sweeps`, `/api/helpers`."""
    pol = get_policy(hub)
    active_w = active_worker_count(hub, project) if project else 0
    res = nlp_router.classify_spawn(
        prompt, role=role or kind, project=project or "",
        provider=provider, blind=blind, timeout_s=timeout_s,
        active_workers=active_w,
        max_active_workers=pol.get("max_active_workers", 4),
        max_timeout_s=pol.get("max_timeout_s", 1800),
        hub=hub,
    )
    if res.get("decision") == "BLOCK_BANNED_PROVIDER":
        reason = (
            f"Switchboard categorical provider ban refused {kind} ({res['receipt_id']}): "
            f"{res['recommended_action']}"
        )
        _log_block(actor, project, f"hub:{kind}", reason, nlp_res=res, state_dir=getattr(hub.s, "state_dir", None))
        hub.s.event(actor or "system", "system", reason[:240])
        raise PermissionError(reason)
    if not pol.get("nlp_gate_enabled", True) or is_owner:
        return res
    if actor and actor in set(pol.get("exempt_agents") or ()):
        return res
    if project and project in set(pol.get("exempt_projects") or ()):
        return res
    if not res["allow"]:
        reason = (
            f"Switchboard NLP spawn gate refused {kind} ({res['receipt_id']}, {res['decision']}): "
            f"{res['recommended_action']}"
        )
        _log_block(actor, project, f"hub:{kind}", reason, nlp_res=res, state_dir=getattr(hub.s, "state_dir", None))
        hub.s.event(actor or "system", "system", reason[:240])
        raise PermissionError(reason)
    return res
