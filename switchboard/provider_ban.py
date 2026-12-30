"""Network-wide categorical provider hard-block (fail-closed, owner-only policy, pure stdlib).

Enforces the repository's MITNC-1.0 / Axiom-0 NO CLAUDE policy by default (`DEFAULT_BANNED = ("claude",)`),
with strictly owner-only runtime policy control (`POST /api/provider-ban`).

Single source of truth imported across:
- `quota.py`, `spawner.py` (`sb spawn`, `sb sweep`, `_exec_cli_task`, `resolve_cli_bin`),
- `hub.py` (`create_agent`, `dispatch`, `relaunch`, `send`, `/api/agents/<id>/start`, `default_accounts`),
- `memory.py` (`_call`, `_call_claude`, `_call_on`, default writers),
- `terminals.py` (`launch_block`), `runner.py` (`turn_command`), `helpers.py` (`start`),
- `collapse.py` (`wake_project_lead`), `nodes.py` (`pick_account`, `place`, `set_default_provider`),
- `nlp_router.py` (`classify_spawn`),
- `bin/sb-pretool-guard` PreToolUse hook (blocks direct shell `claude` CLI execution & `api.anthropic.com` calls).

Fail-closed: when the `provider_ban` setting is absent or unreadable, `DEFAULT_BANNED = ("claude",)` applies.
Policy mutation (`POST /api/provider-ban`) is strictly owner-only (`_OWNER_ONLY_NEVER_AGENT` in `barrier.py`).
"""
import fnmatch
import json
import os
import re
import sqlite3
import time

SETTING_KEY = "provider_ban"
DEFAULT_BANNED = ("claude",)
DEFAULT_BANNED_MODELS = ("gemini-3.8*",)
DEFAULT_REASON = (
    "Categorical network-wide ban on Anthropic/Claude across all Switchboard projects (MITNC-1.0 / Axiom-0; "
    "antigravity, codex, gemini, hermes, and local open weights unaffected); gemini-3.8* hard-blocked"
)
PROVIDER_ALIASES = {
    "anthropic": "claude",
    "claude-code": "claude",
    "claudecode": "claude",
    "claude_code": "claude",
}
KNOWN_PROVIDERS = ("claude", "codex", "antigravity", "hermes", "atlas-ingine", "deepseek")

# Model-name patterns bound to a banned provider (checked when `claude` is banned).
_CLAUDE_MODEL_RX = re.compile(
    r"(?:^|[/:\s])(?:claude(?:[-_.\s].*)?|anthropic[/:\s].*|"
    r"(?:claude[-_.]?)?(?:opus|sonnet|haiku|fable)(?:[-_.0-9].*)?)$",
    re.I,
)
_GEMINI_38_RX = re.compile(r"(?:^|[/:\s])gemini[-_.\s]*3\.8(?:[-_.\s].*)?$", re.I)
_AGY_38_EXEC_RX = re.compile(
    r"^(?:(?:sudo|timeout\s+\S+|nohup|exec|nice(?:\s+-n\s+\S+)?|stdbuf\s+\S+)\s+)*"
    r"(?:/[^\s'\"]+/)?(?:agy|antigravity)(?=\s).*(?:--model|-m)[\s=]+['\"]?gemini[-_.]?3\.8",
    re.I,
)

# Shell PreToolUse guard patterns (<1 ms): catches direct `claude` binary execution & Anthropic API host calls.
SHELL_TOOLS = frozenset({"run_command", "Bash"})
_ENV_PREFIX_RX = re.compile(
    r"^(?:(?:env\s+(?:-[^\s]+\s+)*)?(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)*)"
)
_SAFE_NON_EXEC_WRAPPER_RX = re.compile(
    r"^(?:sb\s+|python3?\s+(?:-[A-Za-z]+\s+)*(?:-m\s+(?:unittest|pytest|py_compile)|tests?/|scripts/test_)|"
    r"pytest\b|grep\b|egrep\b|fgrep\b|rg\b|ripgrep\b|echo\b|printf\b|git\b|cat\b|sed\b|awk\b|"
    r"head\b|tail\b|wc\b|sort\b|uniq\b|ls\b|stat\b|test\b|which\b|command\s+-v\b|type\b)",
    re.I,
)
_CLAUDE_EXEC_RX = re.compile(
    r"^(?:(?:sudo|timeout\s+\S+|nohup|exec|nice(?:\s+-n\s+\S+)?|stdbuf\s+\S+)\s+)*"
    r"(?:(?:/[^\s'\"]+/)?claude(?=\s|$)"
    r"|npx\s+(?:-[^\s]+\s+)*(?:@anthropic-ai/claude-code|claude-code)(?=\s|$)"
    r"|node\s+[^\s'\"]*(?:@anthropic-ai/claude-code|claude-code)[^\s'\"]*(?=\s|$)"
    r"|python3?\s+(?:-[A-Za-z]+\s+)*-m\s+anthropic(?=\s|$))",
    re.I,
)
_ANTHROPIC_API_HOST_RX = re.compile(
    r"\bhttps?://(?:[a-z0-9.-]+\.)?anthropic\.com\b|\bapi\.anthropic\.com\b",
    re.I,
)
_NETWORK_CLIENT_RX = re.compile(
    r"\b(?:curl|wget|http|xh|python3?|node|ruby|perl|nc|ncat|socat|openssl)\b",
    re.I,
)

DEFAULTS = {
    "banned": list(DEFAULT_BANNED),
    "banned_models": list(DEFAULT_BANNED_MODELS),
    "block_shell_cli": True,
    "block_api_host": True,
    "reason": DEFAULT_REASON,
}


def _store(hub_or_store):
    if hub_or_store is None:
        return None
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def normalize_provider(name):
    """Canonical lowercase provider id (collapsing anthropic/claude-code aliases onto `claude`)."""
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    return PROVIDER_ALIASES.get(raw, raw)


def _normalize_policy(raw):
    cfg = {
        "banned": list(DEFAULT_BANNED),
        "banned_models": list(DEFAULT_BANNED_MODELS),
        "block_shell_cli": True,
        "block_api_host": True,
        "reason": DEFAULT_REASON,
    }
    if isinstance(raw, dict):
        if "banned" in raw and isinstance(raw["banned"], (list, tuple, set)):
            seen = []
            for p in raw["banned"]:
                np = normalize_provider(p)
                if np and np not in seen:
                    seen.append(np)
            cfg["banned"] = sorted(seen)
        if "banned_models" in raw and isinstance(raw["banned_models"], (list, tuple, set)):
            seen_m = []
            for m in raw["banned_models"]:
                nm = str(m or "").strip().lower()
                if nm and nm not in seen_m:
                    seen_m.append(nm)
            cfg["banned_models"] = sorted(seen_m)
        if "block_shell_cli" in raw:
            cfg["block_shell_cli"] = bool(raw["block_shell_cli"])
        if "block_api_host" in raw:
            cfg["block_api_host"] = bool(raw["block_api_host"])
        if isinstance(raw.get("reason"), str) and raw["reason"].strip():
            cfg["reason"] = raw["reason"].strip()[:400]
    return cfg


def _read_db_policy(state_dir=None):
    """Read-only SQLite lookup (<1.5 ms) for PreToolUse hooks. Fails closed to DEFAULTS on any error."""
    sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
    db_path = os.path.join(sdir, "hub.db")
    if not os.path.exists(db_path):
        return _normalize_policy(None)
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT value FROM settings WHERE key=?", (SETTING_KEY,)).fetchone()
        raw = json.loads(row["value"]) if (row and row["value"]) else None
        return _normalize_policy(raw)
    except Exception:
        return _normalize_policy(None)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def get_policy(hub_or_store=None, *, state_dir=None):
    """Return active network-wide provider-ban policy (fail-closed: `banned=['claude']` when unset)."""
    s = _store(hub_or_store)
    if s is not None:
        try:
            raw = s.setting(SETTING_KEY, None)
        except Exception:
            raw = None
        return _normalize_policy(raw)
    if state_dir is not None:
        return _read_db_policy(state_dir=state_dir)
    return _normalize_policy(None)


def set_policy(hub_or_store, patch, *, actor="owner"):
    """Strictly owner-only: update network-wide provider-ban policy."""
    if actor != "owner":
        raise PermissionError("provider-ban policy changes are strictly owner-only")
    if not isinstance(patch, dict):
        raise ValueError("policy patch must be a JSON object")
    s = _store(hub_or_store)
    if s is None:
        raise ValueError("store is required to persist provider-ban policy")
    cur = get_policy(s)
    banned = set(cur["banned"])
    if "banned" in patch and isinstance(patch["banned"], (list, tuple, set)):
        banned = {normalize_provider(x) for x in patch["banned"] if normalize_provider(x)}
    for key, op in (("ban", "add"), ("unban", "rm")):
        vals = patch.get(key)
        if vals:
            items = vals if isinstance(vals, (list, tuple, set)) else [vals]
            for v in items:
                nv = normalize_provider(v)
                if not nv:
                    continue
                if op == "add":
                    banned.add(nv)
                else:
                    banned.discard(nv)
    cur["banned"] = sorted(banned)
    bm = set(cur.get("banned_models") or ())
    if "banned_models" in patch and isinstance(patch["banned_models"], (list, tuple, set)):
        bm = {str(x).strip().lower() for x in patch["banned_models"] if str(x or "").strip()}
    for key, op in (("ban_model", "add"), ("unban_model", "rm")):
        vals = patch.get(key)
        if vals:
            items = vals if isinstance(vals, (list, tuple, set)) else [vals]
            for v in items:
                nv = str(v or "").strip().lower()
                if not nv:
                    continue
                if op == "add":
                    bm.add(nv)
                else:
                    bm.discard(nv)
    cur["banned_models"] = sorted(bm)
    for k in ("block_shell_cli", "block_api_host"):
        if k in patch and patch[k] is not None:
            cur[k] = bool(patch[k])
    if isinstance(patch.get("reason"), str) and patch["reason"].strip():
        cur["reason"] = patch["reason"].strip()[:400]
    norm = _normalize_policy(cur)
    s.set_setting(SETTING_KEY, norm)
    s.event(
        "owner",
        "system",
        f"provider_ban updated: banned={norm['banned']} shell={norm['block_shell_cli']} api={norm['block_api_host']}",
    )
    return norm


def banned_providers(hub_or_store=None, *, state_dir=None):
    """Return frozenset of currently banned canonical provider names."""
    return frozenset(get_policy(hub_or_store, state_dir=state_dir)["banned"])


def is_banned(provider, hub_or_store=None, *, state_dir=None):
    """True iff `provider` (or alias such as `anthropic`) is currently hard-blocked."""
    np = normalize_provider(provider)
    if not np:
        return False
    return np in banned_providers(hub_or_store, state_dir=state_dir)


def banned_models(hub_or_store=None, *, state_dir=None):
    """Return frozenset of currently banned lowercase model patterns."""
    return frozenset(get_policy(hub_or_store, state_dir=state_dir).get("banned_models") or ())


def _is_explicitly_banned_model(model, hub_or_store=None, *, state_dir=None):
    m = str(model or "").strip()
    if not m:
        return False
    low = m.lower()
    pats = banned_models(hub_or_store, state_dir=state_dir)
    if "gemini-3.8*" in pats and _GEMINI_38_RX.search(m):
        return True
    return any(fnmatch.fnmatchcase(low, pat) for pat in pats)


def is_banned_model(model, hub_or_store=None, *, state_dir=None):
    """True iff `model` names a model belonging to a banned provider or an explicitly banned model pattern."""
    m = str(model or "").strip()
    if not m:
        return False
    banned = banned_providers(hub_or_store, state_dir=state_dir)
    if "claude" in banned and _CLAUDE_MODEL_RX.search(m):
        return True
    return _is_explicitly_banned_model(m, hub_or_store, state_dir=state_dir)


def ban_message(provider, *, action="operation", model=None):
    """Canonical error string raised whenever a hard-blocked provider/model is requested."""
    np = normalize_provider(provider) or "claude"
    detail = f" (model={model!r})" if model else ""
    return (
        f"PROVIDER_BANNED: provider {np!r}{detail} is categorically hard-blocked network-wide across all "
        f"Switchboard projects (direct owner directive 2026-12-19; antigravity, codex, and local open weights "
        f"unaffected). Refused: {action}."
    )


def banned_model_message(model, *, action="operation"):
    """Canonical error string raised whenever a hard-blocked model (e.g. gemini-3.8*) is requested."""
    return (
        f"MODEL_BANNED: model {model!r} is categorically hard-blocked network-wide across all Switchboard "
        f"projects (direct owner directive 2026-12-19: never use gemini-3.8*; use gemini-helium-* for cheap "
        f"tasks or gemini-4-neon-xhigh for heavy audits). Refused: {action}."
    )


def check_provider(provider, hub_or_store=None, *, model=None, models=None, action="operation"):
    """Fail closed with PermissionError if `provider`, `model`, or `models` references a banned provider or model."""
    if provider and is_banned(provider, hub_or_store):
        raise PermissionError(ban_message(provider, action=action, model=model))
    if model and is_banned_model(model, hub_or_store):
        if _is_explicitly_banned_model(model, hub_or_store):
            raise PermissionError(banned_model_message(model, action=action))
        raise PermissionError(ban_message("claude", action=action, model=model))
    if isinstance(models, dict):
        for k, v in models.items():
            if is_banned(k, hub_or_store):
                raise PermissionError(ban_message(k, action=action, model=v))
            if v and is_banned_model(v, hub_or_store):
                if _is_explicitly_banned_model(v, hub_or_store):
                    raise PermissionError(banned_model_message(v, action=action))
                raise PermissionError(ban_message(k or "claude", action=action, model=v))


def check_providers(providers=None, hub_or_store=None, *, provider=None, model=None, models=None, action="operation"):
    """Fail closed with PermissionError if explicit `provider`/`providers`/`model`/`models` asks for a banned provider.

    Wildcards `'any'` / `'all'` are permitted and expand strictly to non-banned providers.
    """
    if provider:
        toks = [x.strip() for x in str(provider).split(",") if x.strip()]
        for t in toks:
            if t.lower() not in ("any", "all"):
                check_provider(t, hub_or_store, action=action)
    if providers is not None:
        if isinstance(providers, str):
            toks = [x.strip() for x in providers.split(",") if x.strip()]
        else:
            toks = [str(x).strip() for x in providers if str(x).strip()]
        for t in toks:
            if t.lower() not in ("any", "all"):
                check_provider(t, hub_or_store, action=action)
    check_provider(None, hub_or_store, model=model, models=models, action=action)


def filter_allowed(providers, hub_or_store=None):
    """Return tuple of `providers` excluding any banned provider."""
    banned = banned_providers(hub_or_store)
    return tuple(p for p in providers if normalize_provider(p) not in banned)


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


def _log_block(agent, tool_name, reason, snippet="", state_dir=None):
    try:
        sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
        lpath = os.path.join(sdir, "provider-ban-guard.jsonl")
        os.makedirs(os.path.dirname(lpath), exist_ok=True)
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "agent": agent or None,
            "tool": tool_name,
            "snippet": (snippet or "")[:240],
            "reason": (reason or "")[:260],
        }
        with open(lpath, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def recent_blocks(limit=25, state_dir=None):
    """Return newest `limit` recorded provider-ban denials from `provider-ban-guard.jsonl`."""
    sdir = state_dir or os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
    lpath = os.path.join(sdir, "provider-ban-guard.jsonl")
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


def check_tool(tool_name, args, *, cwd="", agent_id=None, state_dir=None):
    """PreToolUse check (<1 ms fast path): block shell execution of banned CLIs or API hosts.

    Categorical across all agents/projects (no agent exemptions; only human raw shell SB_AGENT=owner exempt).
    Returns denial reason string or None.
    """
    tname = str(tool_name or "").strip()
    if tname not in SHELL_TOOLS:
        return None
    aid = agent_id if agent_id is not None else os.environ.get("SB_AGENT", "").strip()
    if aid == "owner":
        return None
    if not isinstance(args, dict):
        return None
    cmd = args.get("CommandLine") if "CommandLine" in args else args.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    low = cmd.lower()
    has_claude = ("claude" in low) or ("anthropic" in low)
    has_38 = "3.8" in low and ("agy" in low or "antigravity" in low)
    if not has_claude and not has_38:
        return None

    pol = get_policy(state_dir=state_dir)
    claude_banned = "claude" in set(pol["banned"])
    g38_banned = "gemini-3.8*" in set(pol.get("banned_models") or ())
    if not ((has_claude and claude_banned) or (has_38 and g38_banned)):
        return None

    for seg in _split_shell_segments(cmd):
        clean = _ENV_PREFIX_RX.sub("", seg).strip()
        if not clean:
            continue
        if _SAFE_NON_EXEC_WRAPPER_RX.match(clean):
            continue
        if claude_banned and pol.get("block_shell_cli", True) and _CLAUDE_EXEC_RX.match(clean):
            reason = (
                "BLOCKED BY SWITCHBOARD CATEGORICAL PROVIDER BAN: "
                + ban_message("claude", action="direct shell CLI execution")
            )
            _log_block(aid, tname, reason, snippet=clean, state_dir=state_dir)
            return reason
        if (
            claude_banned
            and pol.get("block_api_host", True)
            and _ANTHROPIC_API_HOST_RX.search(clean)
            and _NETWORK_CLIENT_RX.search(clean)
        ):
            reason = (
                "BLOCKED BY SWITCHBOARD CATEGORICAL PROVIDER BAN: "
                + ban_message("claude", action="direct Anthropic API network call")
            )
            _log_block(aid, tname, reason, snippet=clean, state_dir=state_dir)
            return reason
        if g38_banned and pol.get("block_shell_cli", True) and _AGY_38_EXEC_RX.match(clean):
            reason = (
                "BLOCKED BY SWITCHBOARD MODEL BAN: "
                + banned_model_message("gemini-3.8*", action="direct agy CLI execution")
            )
            _log_block(aid, tname, reason, snippet=clean, state_dir=state_dir)
            return reason
    return None
