"""Unified detection of out-of-tokens (quota/rate limit) and out-of-context agents across Claude, Codex, and Antigravity.

Single source of truth queried by:
- hub.send()           refuses agent-to-agent pings to exhausted targets so agents stop hammering dead terminals
- terminals.tick()     holds queued non-slash messages while a target is exhausted instead of typing them into a wall
- terminals._confirm() fails delivered messages whose turn ended on a token/context error (unblocking --wait & autoclear)
- autoclear.check()    triggers auto-clear when a Claude/Codex transcript hit a context-overflow error
- hub.agent_view() / project_context() / sb agents / sb context / dashboard UI / inbox lead routing / work_nudge
"""
import json
import os
import re
import time

from . import accounts, discovery, transcript
from .store import epoch, iso_from_epoch
from .terminals import is_fable

PROVIDERS = ("claude", "codex", "antigravity", "hermes")

RECOVERY_SLASH_RE = re.compile(r"^\s*/(?:clear|compact|new|exit|model)\b", re.I)

# Screen patterns (Antigravity, Codex, Claude)
AGY_QUOTA_RE = re.compile(
    r"^\s*⚠\s*(?:RESOURCE_EXHAUSTED\s*\(code 429\):\s*)?"
    r"([^\n]*(?:quota\s+(?:reached|exceeded|exhausted)|rate\s+limit|RESOURCE_EXHAUSTED)[^\n]*?)\s*$",
    re.I | re.M,
)
AGY_CONTEXT_RE = re.compile(
    r"(?:reduce the size of the prompt or conversation history"
    r"|^\s*⚠[^\n]*(?:context\s+(?:limit|length|window)|prompt\s+is\s+too\s+long|token\s+limit|too\s+many\s+tokens))",
    re.I | re.M,
)
CODEX_QUOTA_RE = re.compile(
    r"^\s*■\s*([^\n]*(?:hit your usage limit|usage limit|rate limit|out of credits)[^\n]*?)\s*$",
    re.I | re.M,
)
CODEX_CONTEXT_RE = re.compile(
    r"^\s*■\s*([^\n]*(?:context window|context length|prompt is too long|too many tokens)[^\n]*?)\s*$",
    re.I | re.M,
)

# Transcript error text matchers (only evaluated on synthetic / API error entries, never on normal prose)
TOKEN_ERR_RE = re.compile(
    r"(?:hit your [^\n]{0,40}limit|usage[ _]limit|out of (?:extra )?usage credits|rate[ _]limit"
    r"|quota\s+(?:reached|exceeded|exhausted)|credit balance is too low|RESOURCE_EXHAUSTED)",
    re.I,
)
CONTEXT_ERR_RE = re.compile(
    r"(?:prompt is too long|context limit|conversation is too long"
    r"|exceeds?\s+(?:the\s+)?(?:maximum\s+)?context|input length[^\n]{0,60}exceed"
    r"|context_length_exceeded|context_window_exceeded"
    r"|reduce the size of the prompt or conversation history|too many tokens)",
    re.I,
)
RESETS_IN_RE = re.compile(r"Resets in ((?:\d+h)?(?:\d+m)?(?:\d+s)?)", re.I)

_tx_cache = {}  # path -> (mtime_ns, size, result_or_None)
_TX_CACHE_MAX = 512


def is_recovery_slash(text):
    """True for slash commands that can recover an out-of-context or exhausted terminal (/clear, /compact, /new)."""
    return bool(RECOVERY_SLASH_RE.match(text or ""))


def _parse_resets_in(text, base_epoch=None):
    m = RESETS_IN_RE.search(text or "")
    if not m or not m.group(1):
        return None
    secs = sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u.lower()] for n, u in re.findall(r"(\d+)([hms])", m.group(1), re.I))
    if secs <= 0:
        return None
    return iso_from_epoch((base_epoch or time.time()) + secs)


def _handoff_available(store, agent, use):
    """True when automatic account handoff is enabled and another account of the same provider has room."""
    from . import handoff
    if not agent or agent.get("provider") not in handoff.PROVIDERS:
        return False
    cfg = handoff.settings(store)
    if not cfg.get("enabled"):
        return False
    return bool(handoff.best_account(store, agent, use or {}, cfg))


def transcript_exhaustion(path, provider):
    """Check if the tail of a Claude or Codex transcript ended on a token-limit or context-overflow error.
    Returns {kind, source, reason, resets, since} or None. Cached by (mtime_ns, size)."""
    if not path or provider not in ("claude", "codex"):
        return None
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    cached = _tx_cache.get(path)
    if cached and cached[0] == sig[0] and cached[1] == sig[1]:
        return dict(cached[2]) if cached[2] else None

    found = _scan_transcript(path, provider)
    if len(_tx_cache) >= _TX_CACHE_MAX:
        _tx_cache.clear()
    _tx_cache[path] = (sig[0], sig[1], found)
    return dict(found) if found else None


def _scan_transcript(path, provider):
    if provider == "claude":
        try:
            for line in transcript._reverse_lines(path, 4 << 20):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") not in ("user", "assistant") or e.get("isMeta"):
                    continue
                if e["type"] == "user":
                    return None  # a newer user prompt has not produced an error yet
                msg = e.get("message") or {}
                is_err = bool(e.get("apiError") or e.get("isApiErrorMessage") or msg.get("model") == "<synthetic>")
                if not is_err:
                    return None  # healthy assistant turn on top
                text = " ".join(
                    c.get("text", "") for c in (msg.get("content") or []) if isinstance(c, dict)
                ).strip()
                ts = e.get("timestamp")
                api_err = e.get("apiError") or ""
                err_code = e.get("error") or ""
                if CONTEXT_ERR_RE.search(text) or (err_code == "invalid_request" and "too long" in text.lower()):
                    return {
                        "kind": "out_of_context",
                        "source": "transcript_context",
                        "reason": text[:200] or "Prompt is too long",
                        "resets": None,
                        "since": ts,
                    }
                if api_err in transcript.LIMIT_ERRORS or TOKEN_ERR_RE.search(text):
                    return {
                        "kind": "out_of_tokens",
                        "source": "transcript_quota",
                        "reason": text[:200] or api_err or "Claude usage limit reached",
                        "resets": None,
                        "since": ts,
                    }
                # benign synthetic notes ("No response requested.") sit on top; keep scanning
        except OSError:
            return None
        return None

    if provider == "codex":
        try:
            for line in transcript._reverse_lines(path, 4 << 20):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                t = e.get("type")
                p = e.get("payload") or {}
                if t == "response_item" and p.get("type") == "message" and p.get("role") == "assistant":
                    return None  # a real assistant reply landed after any older error
                if t == "event_msg" and p.get("type") == "task_complete":
                    err = p.get("error")
                    if err:
                        code = (err.get("codex_error_info") or "") if isinstance(err, dict) else ""
                        msg = (err.get("message") or "") if isinstance(err, dict) else str(err)
                        ts = e.get("timestamp")
                        if code == "usage_limit_exceeded" or TOKEN_ERR_RE.search(msg):
                            return {
                                "kind": "out_of_tokens",
                                "source": "transcript_quota",
                                "reason": msg.strip()[:200] or "Codex usage limit exceeded",
                                "resets": None,
                                "since": ts,
                            }
                        if code == "context_window_exceeded" or CONTEXT_ERR_RE.search(msg):
                            return {
                                "kind": "out_of_context",
                                "source": "transcript_context",
                                "reason": msg.strip()[:200] or "Codex context window exceeded",
                                "resets": None,
                                "since": ts,
                            }
                    if p.get("last_agent_message"):
                        return None
        except OSError:
            return None
    return None


def screen_exhaustion(screen, provider, last_output=None):
    """Detect out-of-tokens or out-of-context from a terminal's mirrored screen at rest."""
    if not screen or provider not in PROVIDERS:
        return None
    if provider == "antigravity":
        from . import stuck
        turn = stuck.last_turn(screen)
        if not turn:
            return None
        tail = "\n".join([l for l in turn.splitlines() if l.strip()][-5:])
        m = AGY_QUOTA_RE.search(tail)
        if m:
            reason = m.group(1).strip()[:200]
            return {
                "kind": "out_of_tokens",
                "source": "screen_quota",
                "reason": reason,
                "resets": _parse_resets_in(reason, last_output),
                "since": iso_from_epoch(last_output) if last_output else None,
            }
        if AGY_CONTEXT_RE.search(tail) or stuck.ASKS.search(" ".join(turn.split())):
            reason = ("API refused conversation size (needs /compact)" if stuck.TOO_BIG.search(turn)
                      else "agent asked for /compact (context full)")
            return {
                "kind": "out_of_context",
                "source": "screen_context",
                "reason": reason,
                "resets": None,
                "since": iso_from_epoch(last_output) if last_output else None,
            }
        return None

    if provider == "codex":
        tail = "\n".join([l for l in screen.splitlines() if l.strip()][-10:])
        m = CODEX_QUOTA_RE.search(tail)
        if m:
            return {
                "kind": "out_of_tokens",
                "source": "screen_quota",
                "reason": m.group(1).strip()[:200],
                "resets": None,
                "since": iso_from_epoch(last_output) if last_output else None,
            }
        m = CODEX_CONTEXT_RE.search(tail)
        if m:
            return {
                "kind": "out_of_context",
                "source": "screen_context",
                "reason": m.group(1).strip()[:200],
                "resets": None,
                "since": iso_from_epoch(last_output) if last_output else None,
            }
    return None


def account_exhaustion(store, agent, use=None, now=None):
    """Account-level token exhaustion: Credit Guard, or an applicable account limit at 100% / active quota 429
    with no fallback account that handoff can move the agent to."""
    if not agent or agent.get("provider") not in PROVIDERS:
        return None
    from . import autopilot, handoff
    if autopilot.credit_blocked(store, agent):
        return {
            "kind": "out_of_tokens",
            "source": "credit_guard",
            "reason": "Credit Guard active: only allowlisted coordinator agents may use Antigravity usage credits",
            "resets": None,
            "since": None,
        }
    use = use if use is not None else accounts.usage()
    acct_name = agent.get("account")
    acct = (use or {}).get(acct_name)
    if not acct or acct.get("error"):
        return None
    now_s = time.time() if now is None else now
    cfg = handoff.settings(store)
    is_reserve = acct_name in (cfg.get("reserve") or ())
    if not acct.get("read_at") or (acct.get("stale") and not is_reserve):
        return None

    cred = acct.get("credits") if agent.get("provider") == "antigravity" else None
    rem_credits = int(cred.get("remaining") or 0) if isinstance(cred, dict) else 0
    # Extra usage credits activate ONLY when toggled ON AND zero non-parked accounts have >0% base tokens left
    cred_eff, cred_why = handoff.extra_usage_effective(store, agent, use=use, now=now_s)
    has_credits = cred_eff and rem_credits > 0

    hit_lim = None
    for l in acct.get("limits") or []:
        k = l.get("key") or ""
        if k.startswith("other_"):
            continue
        if k == "fable" and not is_fable(agent.get("model")):
            continue
        resets = l.get("resets")
        if resets and epoch(resets) <= now_s:
            continue  # reset time has already passed
        used = l.get("used")
        if k == "quota":
            if used == 100 and not has_credits:
                hit_lim = l
                break
        elif used is not None and used >= 100:
            if has_credits:
                continue  # base weekly/session limit is at 0% remaining, but extra usage credits keep this agent live
            hit_lim = l
            break

    if not hit_lim:
        return None
    if _handoff_available(store, agent, use):
        return None  # handoff will automatically move this agent to an account with room

    resets = hit_lim.get("resets")
    label = hit_lim.get("label") or hit_lim.get("key") or "Quota"
    reason = f"{agent['provider']}/{acct_name} {label} at 100%"
    if resets:
        reason += f", resets {resets[:16].replace('T', ' ')}Z"
    if agent.get("provider") == "antigravity" and rem_credits > 0:
        if not agent.get("use_credits"):
            reason += f" (extra usage off; {rem_credits:,} credits available)"
        elif cred_why.startswith("base_tokens_remaining:"):
            reason += f" (extra usage gated: base tokens remain on {cred_why.split(':', 1)[1]})"
    return {
        "kind": "out_of_tokens",
        "source": "account_quota",
        "reason": reason,
        "resets": resets,
        "since": acct.get("read_at"),
    }


def _quota_recovered_since(use, agent, since_iso, now_s):
    """True when fresh account usage read AFTER a transcript token error shows all applicable limits below 100%."""
    if not use or not agent or not since_iso:
        return False
    acct = use.get(agent.get("account"))
    if not acct or acct.get("error") or acct.get("stale") or not acct.get("read_at"):
        return False
    err_t = epoch(since_iso)
    read_t = epoch(acct["read_at"])
    if not err_t or read_t <= err_t + 60:
        return False
    lims = [l for l in (acct.get("limits") or [])
            if not (l.get("key") or "").startswith("other_")
            and (l.get("key") != "fable" or is_fable(agent.get("model")))]
    if not lims:
        return False
    for l in lims:
        resets = l.get("resets")
        if resets and epoch(resets) <= now_s:
            continue
        if l.get("key") == "quota" and l.get("used") == 100:
            return False
        if l.get("used") is not None and l["used"] >= 100:
            return False
    return True


def turn_error(agent, path=None, screen=None, since=0.0, last_output=None):
    """Exhaustion error that terminated a delivered turn at or after `since`, for terminals._confirm_one()."""
    if not agent or agent.get("provider") not in PROVIDERS:
        return None
    prov = agent["provider"]
    if path and prov in ("claude", "codex"):
        tx = transcript_exhaustion(path, prov)
        if tx and (not since or not tx.get("since") or epoch(tx["since"]) >= since - 2):
            return tx
    if screen and prov in ("antigravity", "codex"):
        sc = screen_exhaustion(screen, prov, last_output=last_output)
        if sc and (not since or not last_output or last_output >= since - 2):
            return sc
    return None


def status(hub_or_terms, agent, use=None, now=None):
    """Return {kind, source, reason, resets, since} if `agent` is currently out of tokens or out of context, else None."""
    if not agent or agent.get("gone") or agent.get("provider") not in PROVIDERS:
        return None
    aid = agent["id"]
    store = getattr(hub_or_terms, "s", None)
    terms = getattr(hub_or_terms, "t", None)
    if terms is None and hasattr(hub_or_terms, "term"):
        terms = hub_or_terms
    if terms and aid in getattr(terms, "switching", ()):
        return None

    now_s = time.time() if now is None else now
    if use is None:
        ho = getattr(hub_or_terms, "handoff", None)
        use = ho.cached_usage() if ho is not None else {}

    # 1. Account-level exhaustion (Credit Guard or 100% quota with no handoff account)
    if store is not None:
        acc_ex = account_exhaustion(store, agent, use=use, now=now_s)
        if acc_ex:
            return acc_ex

    # 2. Live terminal screen (when running and at rest)
    t = terms.term(aid) if terms else None
    started_at = 0.0
    if t and t.alive:
        started_at = (t.state.get("started_at") or 0.0) if isinstance(getattr(t, "state", None), dict) else 0.0
        ready, busy, _ = t.view()
        if ready and not busy:
            sc = screen_exhaustion(t.text(), agent["provider"], last_output=t.last_output)
            if sc:
                if sc["kind"] == "out_of_tokens":
                    if store is not None and _handoff_available(store, agent, use):
                        return None
                    acct = (use or {}).get(agent.get("account")) or {}
                    cred = acct.get("credits") if agent["provider"] == "antigravity" else None
                    from . import handoff
                    cred_eff, _ = handoff.extra_usage_effective(store, agent, use=use, now=now_s)
                    if cred_eff and isinstance(cred, dict) and (cred.get("remaining") or 0) > 0:
                        cred_at = cred.get("read_at_epoch") or epoch(cred.get("read_at"))
                        if cred_at and (t.last_output or 0) < cred_at:
                            sc = None  # older pre-credits screen error superseded by fresh remaining > 0
                if sc:
                    return sc

    # 3. Transcript tail error (Claude Prompt is too long / usage_limit_reached, Codex usage_limit_exceeded / context_window_exceeded)
    if agent.get("session_id") and agent["provider"] in ("claude", "codex"):
        path = discovery.transcript_path(agent["provider"], agent.get("session_id"), agent.get("account"))
        tx = transcript_exhaustion(path, agent["provider"])
        if tx:
            if tx["kind"] == "out_of_context":
                return tx
            # out_of_tokens from transcript: clears if CLI relaunched after it (including fast <2s account switches),
            # account recovered, or handoff has room
            err_t = epoch(tx.get("since"))
            if started_at and err_t and err_t < started_at:
                tx = None
            elif _quota_recovered_since(use, agent, tx.get("since"), now_s):
                tx = None
            elif store is not None and _handoff_available(store, agent, use):
                tx = None
            if tx:
                return tx

    # 4. Hard 100% context window fallback (Claude/Codex only).
    # Antigravity (agy) auto-compacts automatically on its next turn even near/above ~512K; blocking delivery
    # synthetically on ct >= cw prevents agy from taking that turn to auto-compact. For agy, rely on actual
    # screen context errors (AGY_CONTEXT_RE / prompt-size error / explicit /compact ask) checked in step 2.
    if agent["provider"] != "antigravity":
        ct = agent.get("context_tokens") or 0
        cw = agent.get("context_window") or 0
        if cw > 0 and ct >= cw:
            return {
                "kind": "out_of_context",
                "source": "context_window",
                "reason": f"context window full ({ct // 1000}k/{cw // 1000}k tokens)",
                "resets": None,
                "since": agent.get("last_activity"),
            }

    return None


def redact(ex):
    """Return a safe redacted exhaustion projection with zero terminal/transcript-derived text (F07)."""
    if not isinstance(ex, dict):
        return ex
    return {
        "kind": ex.get("kind"),
        "reason": "[BLINDED]",
    }


def short_tag(ex):
    """Short state column tag for CLI listings."""
    if not ex:
        return ""
    return "no-ctx" if ex.get("kind") == "out_of_context" else "no-tokens"


def format_refusal(agent, ex, peers=None):
    """Clear refusal message returned to an agent that tries to ping an exhausted target."""
    aid = agent["id"]
    if ex["kind"] == "out_of_context":
        msg = (f"cannot send to {aid}: agent is out of context ({ex['reason']}). "
               f"Do not keep pinging; wait for Switchboard auto-clear or the owner to run /clear or /compact.")
    else:
        msg = (f"cannot send to {aid}: agent is out of tokens ({ex['reason']}). "
               f"Do not keep pinging until quota resets or the owner switches its account.")
    if peers:
        msg += f" Healthy agents on {agent.get('project')}: {', '.join(peers[:5])}."
    return msg
