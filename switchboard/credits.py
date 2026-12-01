"""Antigravity extra usage credits tracking: reads `agy -p "/credits"` per account on a background thread,
persists balance changes and burn history across restarts, correlates spend drops with transcript turns/tokens,
and feeds both exhaustion checks (accounts with Remaining credits > 0 can keep running past 0% free weekly quota)
and cost/burn-rate reporting on the account card and `sb credits`.
"""
import json
import os
import re
import select
import subprocess
import tempfile
import threading
import time

from . import antigravity, discovery
from .store import STATE, epoch, iso_from_epoch, now, private_dir

TTL_S = 120          # refresh each Antigravity account's /credits every 2 minutes
AUTH_TTL_S = 300     # back off on auth-required responses without spawning browser prompts
LAST_GOOD_S = 6 * 3600
CREDITS_RE = re.compile(r"Remaining\s+credits\s*[:\t ]+([\d,]+)", re.I)

_lock = threading.Lock()
_cache = {}       # home -> {"at": float, "ttl": float, "remaining": int|None, "last_good": (at, int)|None, "busy": bool}
_log_cache = {}   # log_path -> (mtime_ns, size, [entries])


def _state_root(state_dir=None):
    return os.path.expanduser(state_dir or os.environ.get("SB_STATE", STATE))


def state_path(state_dir=None):
    return os.path.join(_state_root(state_dir), "agy_credits_state.json")


def ledger_path(state_dir=None):
    return os.path.join(_state_root(state_dir), "agy_credits.jsonl")


def parse(text):
    """Parse `agy -p "/credits"` stdout -> integer remaining credits, or None."""
    m = CREDITS_RE.search(text or "")
    if not m:
        return None
    try:
        return max(0, int(m.group(1).replace(",", "")))
    except ValueError:
        return None


def _run_credits(d=None, timeout=15):
    """Run `agy -p "/credits"` headlessly, killing immediately if it asks for interactive OAuth login."""
    p = subprocess.Popen(
        ["agy", "-p", "/credits"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tempfile.gettempdir(),
        env=antigravity._headless_env(d),
    )
    buf = bytearray()
    err = bytearray()
    deadline = time.monotonic() + timeout
    fds = [p.stdout.fileno(), p.stderr.fileno()]
    try:
        while fds:
            rem = deadline - time.monotonic()
            if rem <= 0:
                p.kill()
                break
            ready, _, _ = select.select(fds, [], [], min(rem, 0.5))
            if not ready:
                if p.poll() is not None:
                    break
                continue
            for fd in ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    fds.remove(fd)
                    continue
                if fd == p.stdout.fileno():
                    buf.extend(chunk)
                else:
                    err.extend(chunk)
                if b"Authentication required" in buf or b"Authentication required" in err:
                    p.kill()
                    return "", True
    finally:
        try:
            p.wait(timeout=2)
        except subprocess.SubprocessError:
            p.kill()
            p.wait()
        p.stdout.close()
        p.stderr.close()
    return buf.decode("utf-8", "replace"), False


def _load_state(state_dir=None):
    p = state_path(state_dir)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(data, state_dir=None):
    p = state_path(state_dir)
    try:
        private_dir(os.path.dirname(p))
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError:
        pass


def _append_ledger(rec, state_dir=None):
    p = ledger_path(state_dir)
    try:
        private_dir(os.path.dirname(p))
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.chmod(p, 0o600)
    except OSError:
        pass


def _read_ledger(state_dir=None):
    p = ledger_path(state_dir)
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    cached = _log_cache.get(p)
    if cached and cached[0] == sig[0] and cached[1] == sig[1]:
        return cached[2]
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    _log_cache[p] = (sig[0], sig[1], rows)
    return rows


def _correlate_activity(store, account_name, since_epoch, until_epoch):
    """Sum Antigravity PLANNER_RESPONSE turns and tokens on `account_name` during (since_epoch, until_epoch]."""
    if store is None or not since_epoch or until_epoch <= since_epoch:
        return {"turns": 0, "in_tokens": 0, "out_tokens": 0, "cache_read_tokens": 0, "agents": []}
    by_agent = []
    tot_turns = tot_in = tot_out = tot_cache = 0
    for a in store.agents():
        if a.get("gone") or a.get("provider") != "antigravity" or a.get("account") != account_name:
            continue
        sid = a.get("session_id")
        if not sid:
            continue
        path = discovery.transcript_path("antigravity", sid, account_name)
        if not path:
            continue
        try:
            if os.path.getmtime(path) < since_epoch - 5:
                continue
        except OSError:
            continue
        turns = i_tok = o_tok = c_tok = 0
        models = {}
        for line in antigravity.lines_newest_first(path, limit=400):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") != "PLANNER_RESPONSE":
                continue
            ts = epoch(r.get("created_at"))
            if not ts:
                continue
            if ts <= since_epoch:
                break
            if ts > until_epoch + 2:
                continue
            turns += 1
            i_tok += int(r.get("input_tokens") or 0)
            o_tok += int(r.get("output_tokens") or 0)
            c_tok += int(r.get("cache_read_tokens") or 0)
            m = r.get("model") or a.get("model") or "unknown"
            models[m] = models.get(m, 0) + 1
        if turns > 0:
            top_model = max(models, key=models.get) if models else a.get("model")
            by_agent.append({
                "agent": a["id"],
                "model": top_model,
                "turns": turns,
                "in_tokens": i_tok,
                "out_tokens": o_tok,
                "cache_read_tokens": c_tok,
            })
            tot_turns += turns
            tot_in += i_tok
            tot_out += o_tok
            tot_cache += c_tok
    return {
        "turns": tot_turns,
        "in_tokens": tot_in,
        "out_tokens": tot_out,
        "cache_read_tokens": tot_cache,
        "agents": by_agent,
    }


def record_sample(account_name, remaining, now_s=None, store=None, state_dir=None):
    """Persist a new credit reading for `account_name`, logging spend/topup deltas to agy_credits.jsonl.
    Returns the updated per-account state dict."""
    now_s = time.time() if now_s is None else now_s
    with _lock:
        all_st = _load_state(state_dir)
        cur = dict(all_st.get(account_name) or {})
        prev = cur.get("remaining")
        prev_at = cur.get("read_at") or 0.0
        if prev is None:
            cur = {
                "remaining": remaining,
                "read_at": now_s,
                "changed_at": None,
                "first_seen_at": now_s,
                "first_remaining": remaining,
            }
            _append_ledger({
                "ts": iso_from_epoch(now_s),
                "epoch": now_s,
                "account": account_name,
                "kind": "baseline",
                "prev": remaining,
                "remaining": remaining,
                "delta": 0,
                "spent": 0,
                "topup": 0,
                "elapsed_s": 0,
            }, state_dir=state_dir)
        elif remaining != prev:
            delta = remaining - prev
            spent = max(0, -delta)
            topup = max(0, delta)
            act = _correlate_activity(store, account_name, prev_at, now_s) if spent > 0 else {
                "turns": 0, "in_tokens": 0, "out_tokens": 0, "cache_read_tokens": 0, "agents": []
            }
            _append_ledger({
                "ts": iso_from_epoch(now_s),
                "epoch": now_s,
                "prev_epoch": prev_at,
                "account": account_name,
                "kind": "spend" if spent > 0 else "topup",
                "prev": prev,
                "remaining": remaining,
                "delta": delta,
                "spent": spent,
                "topup": topup,
                "elapsed_s": max(0, int(round(now_s - prev_at))) if prev_at else 0,
                **act,
            }, state_dir=state_dir)
            cur["remaining"] = remaining
            cur["read_at"] = now_s
            cur["changed_at"] = now_s
        else:
            cur["read_at"] = now_s
        all_st[account_name] = cur
        _save_state(all_st, state_dir=state_dir)
        return cur


def _usd(credits_val, usd_per_1k):
    if usd_per_1k is None or credits_val is None:
        return None
    return round(float(credits_val) * float(usd_per_1k) / 1000.0, 4)


def apply_price(cred, usd_per_1k):
    """Attach optional USD fields to an existing credit summary dict (no-op when usd_per_1k is None)."""
    if not isinstance(cred, dict) or usd_per_1k is None:
        return cred
    out = dict(cred)
    out["usd_per_1k"] = float(usd_per_1k)
    out["usd_remaining"] = _usd(out.get("remaining"), usd_per_1k)
    out["usd_spent_1h"] = _usd(out.get("spent_1h"), usd_per_1k)
    out["usd_spent_24h"] = _usd(out.get("spent_24h"), usd_per_1k)
    out["usd_spent_7d"] = _usd(out.get("spent_7d"), usd_per_1k)
    out["usd_spent_total"] = _usd(out.get("spent_total"), usd_per_1k)
    r = out.get("rate_per_h") or 0
    out["usd_per_h"] = _usd(r, usd_per_1k) if r > 0 else 0.0
    out["usd_per_turn_24h"] = _usd(out.get("credits_per_turn_24h"), usd_per_1k)
    return out


def summary(account_name, remaining, read_at_epoch, changed_at_epoch=None, now_s=None, usd_per_1k=None,
            include_recent=False, recent_limit=15, state_dir=None):
    """Build the credit balance + burn-rate + cost summary dict for one Antigravity account."""
    now_s = time.time() if now_s is None else now_s
    rows = [r for r in _read_ledger(state_dir) if r.get("account") == account_name]
    cut_1h = now_s - 3600
    cut_24h = now_s - 86400
    cut_7d = now_s - 7 * 86400

    spent_1h = spent_24h = spent_7d = spent_total = topup_total = 0
    turns_24h = in_24h = out_24h = cache_24h = 0
    oldest_1h_start = None
    oldest_24h_start = None
    events = []

    for r in rows:
        ep = r.get("epoch") or epoch(r.get("ts"))
        sp = int(r.get("spent") or 0)
        tp = int(r.get("topup") or 0)
        spent_total += sp
        topup_total += tp
        if r.get("kind") in ("spend", "topup"):
            events.append(r)
        if sp > 0 and ep >= cut_7d:
            spent_7d += sp
        if sp > 0 and ep >= cut_24h:
            spent_24h += sp
            turns_24h += int(r.get("turns") or 0)
            in_24h += int(r.get("in_tokens") or 0)
            out_24h += int(r.get("out_tokens") or 0)
            cache_24h += int(r.get("cache_read_tokens") or 0)
            st_ep = r.get("prev_epoch") or ep
            if oldest_24h_start is None or st_ep < oldest_24h_start:
                oldest_24h_start = st_ep
        if sp > 0 and ep >= cut_1h:
            spent_1h += sp
            st_ep = r.get("prev_epoch") or ep
            if oldest_1h_start is None or st_ep < oldest_1h_start:
                oldest_1h_start = st_ep

    if spent_1h > 0 and oldest_1h_start is not None:
        span_h = max(0.25, min(1.0, (now_s - oldest_1h_start) / 3600.0))
        rate_per_h = round(spent_1h / span_h, 1)
    elif spent_24h > 0 and oldest_24h_start is not None:
        span_h = max(1.0, min(24.0, (now_s - oldest_24h_start) / 3600.0))
        rate_per_h = round(spent_24h / span_h, 1)
    else:
        rate_per_h = 0.0

    runway_h = round(remaining / rate_per_h, 1) if (rate_per_h > 0 and remaining > 0) else None
    noncache_24h = in_24h + out_24h
    credits_per_turn = round(spent_24h / turns_24h, 2) if turns_24h > 0 and spent_24h > 0 else None
    credits_per_100k = round(spent_24h * 100_000.0 / noncache_24h, 2) if noncache_24h > 0 and spent_24h > 0 else None

    out = {
        "remaining": int(remaining),
        "read_at": iso_from_epoch(read_at_epoch) if read_at_epoch else None,
        "read_at_epoch": read_at_epoch,
        "changed_at": iso_from_epoch(changed_at_epoch) if changed_at_epoch else None,
        "spent_1h": spent_1h,
        "spent_24h": spent_24h,
        "spent_7d": spent_7d,
        "spent_total": spent_total,
        "topup_total": topup_total,
        "rate_per_h": rate_per_h,
        "runway_h": runway_h,
        "turns_24h": turns_24h,
        "noncache_tokens_24h": noncache_24h,
        "cache_read_tokens_24h": cache_24h,
        "credits_per_turn_24h": credits_per_turn,
        "credits_per_100k_tokens_24h": credits_per_100k,
        "usd_per_1k": usd_per_1k,
        "usd_remaining": _usd(remaining, usd_per_1k),
        "usd_spent_1h": _usd(spent_1h, usd_per_1k),
        "usd_spent_24h": _usd(spent_24h, usd_per_1k),
        "usd_spent_7d": _usd(spent_7d, usd_per_1k),
        "usd_spent_total": _usd(spent_total, usd_per_1k),
        "usd_per_h": _usd(rate_per_h, usd_per_1k) if rate_per_h > 0 else (0.0 if usd_per_1k is not None else None),
        "usd_per_turn_24h": _usd(credits_per_turn, usd_per_1k),
    }
    if include_recent:
        out["recent"] = list(reversed(events[-recent_limit:]))
    return out


def _refresh(account_name, config_dir, run, store, state_dir):
    h = antigravity.home(config_dir)
    auth_needed = False
    got = None
    try:
        if run:
            text = run()
            auth_needed = "Authentication required" in (text or "")
        else:
            text, auth_needed = _run_credits(config_dir)
        got = None if auth_needed else parse(text)
    except (OSError, ValueError, subprocess.SubprocessError):
        got = None
    now_s = time.time()
    changed = None
    if got is not None:
        st = record_sample(account_name, got, now_s=now_s, store=store, state_dir=state_dir)
        changed = st.get("changed_at")
    with _lock:
        entry = _cache.setdefault(h, {"at": 0.0, "ttl": TTL_S, "remaining": None, "last_good": None, "busy": False, "changed_at": None})
        entry["at"] = now_s
        entry["ttl"] = AUTH_TTL_S if auth_needed else TTL_S
        entry["remaining"] = got
        if got is not None:
            entry["last_good"] = (now_s, got)
            entry["changed_at"] = changed
        entry["busy"] = False


def reading(account_name, config_dir=None, now_s=None, run=None, wait=False, store=None, usd_per_1k=None,
            include_recent=False, recent_limit=15, state_dir=None):
    """Current credit summary for `account_name` (or None if never read). Non-blocking unless `wait=True`."""
    now_s = time.time() if now_s is None else now_s
    h = antigravity.home(config_dir)
    if run is None and not os.path.isdir(h):
        return None
    with _lock:
        entry = _cache.get(h)
        if entry is None:
            # Hydrate initial cached value from disk across hub restarts so overview/exhausted know immediately
            persisted = _load_state(state_dir).get(account_name)
            entry = {"at": 0.0, "ttl": TTL_S, "remaining": None, "last_good": None, "busy": False, "changed_at": None}
            if persisted and persisted.get("remaining") is not None:
                entry["last_good"] = (persisted.get("read_at") or 0.0, int(persisted["remaining"]))
                entry["changed_at"] = persisted.get("changed_at")
            _cache[h] = entry
        due = (now_s - entry["at"] >= entry["ttl"]) and not entry["busy"]
        if due:
            entry["busy"] = True
    if due:
        if wait:
            _refresh(account_name, config_dir, run, store, state_dir)
        else:
            threading.Thread(
                target=_refresh,
                args=(account_name, config_dir, run, store, state_dir),
                daemon=True,
            ).start()
    with _lock:
        entry = _cache[h]
        rem = entry["remaining"]
        at = entry["at"]
        changed = entry.get("changed_at")
        if rem is None and entry["last_good"] and (now_s - entry["last_good"][0] < LAST_GOOD_S or entry["last_good"][0] > 0):
            at, rem = entry["last_good"]
    if rem is None:
        return None
    if usd_per_1k is None and store is not None:
        usd_per_1k = store.setting("agy_credit_usd_per_1k")
    return summary(
        account_name,
        rem,
        at,
        changed_at_epoch=changed,
        now_s=now_s,
        usd_per_1k=usd_per_1k,
        include_recent=include_recent,
        recent_limit=recent_limit,
        state_dir=state_dir,
    )


def tick(hub, wait=True):
    """Background poll of every Antigravity account's /credits so spend deltas are tracked continuously."""
    usd_per_1k = hub.s.setting("agy_credit_usd_per_1k")
    out = {}
    for a in discovery.accounts():
        if a["kind"] != "antigravity":
            continue
        out[a["name"]] = reading(
            a["name"],
            a.get("config_dir"),
            wait=wait,
            store=hub.s,
            usd_per_1k=usd_per_1k,
        )
    return out


def report(hub, refresh=False, recent_limit=20):
    """Full credit report across all Antigravity accounts for `GET /api/credits` and `sb credits`."""
    usd_per_1k = hub.s.setting("agy_credit_usd_per_1k")
    accts = []
    for a in discovery.accounts():
        if a["kind"] != "antigravity":
            continue
        if refresh:
            h = antigravity.home(a.get("config_dir"))
            with _lock:
                if h in _cache:
                    _cache[h]["at"] = 0.0
        cur = reading(
            a["name"],
            a.get("config_dir"),
            wait=refresh,
            store=hub.s,
            usd_per_1k=usd_per_1k,
            include_recent=True,
            recent_limit=recent_limit,
        )
        enabled_agents = [
            ag["id"] for ag in hub.s.agents()
            if not ag.get("gone") and ag.get("provider") == "antigravity"
            and ag.get("account") == a["name"] and ag.get("use_credits")
        ]
        accts.append({
            "name": a["name"],
            "email": a.get("email"),
            "credits": cur,
            "enabled_agents": enabled_agents,
        })
    return {
        "ts": now(),
        "usd_per_1k": usd_per_1k,
        "accounts": accts,
    }
