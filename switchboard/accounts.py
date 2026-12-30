"""Token limits per account, read from an optional usage cache (SB_USAGE, default ~/.cache/switchboard/usage.json).

Switchboard does not fetch limits itself. If you have a tool that knows them, have it write this file and the account
cards, the limits panel and automatic account handoff use it; without the file nothing is shown and handoff only acts
when a CLI reports a limit on screen. Format:

  {"plans": {"<account name>": {"tier": "max", "read_at": <epoch seconds>,
             "limits": [{"label": "5h" | "wk" | "<model>", "used": <percent>, "resets": <epoch seconds>}]}}}

SB_USAGE_POLL names a command the hub runs every two minutes to refresh the file. Read-only otherwise."""
import base64
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

from . import discovery
from .store import iso_from_epoch

USAGE = os.path.expanduser(os.environ.get("SB_USAGE") or "~/.cache/switchboard/usage.json")
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
STALE_S = 2 * 3600
QUOTA_FRESH_S = 20 * 60
CODEX_CHANGE_COOLDOWN_S = 30.0

_CODEX_POLL_LOCK = threading.Lock()
_LAST_CODEX_DIRECT_POLL = {}

LABELS = {"5h": ("session", "Session (5h)"), "wk": ("weekly", "Weekly"), "Fable": ("fable", "Fable weekly")}


def _oai_live_path():
    return os.path.join(os.path.dirname(USAGE), "oai-live.json")


def _window_label(mins):
    mins = int(mins or 0)
    if mins <= 0:
        return "wk"
    if mins <= 360:
        return "5h"
    if mins >= 7 * 1440 - 60:
        return "wk"
    if mins % 1440 == 0:
        return f"{mins // 1440}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sb-usage-", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _codex_auth_meta(config_dir):
    """Read non-secret Codex auth metadata `(mtime, plan_type)` from `<config_dir>/auth.json`, or `(0.0, None)`."""
    if not config_dir:
        return 0.0, None
    auth_path = os.path.join(os.path.expanduser(config_dir), "auth.json")
    try:
        mt = os.stat(auth_path).st_mtime
    except OSError:
        return 0.0, None
    raw = _read_json(auth_path) or {}
    id_tok = (raw.get("tokens") or {}).get("id_token") or ""
    plan_type = None
    if isinstance(id_tok, str) and id_tok.count(".") == 2:
        try:
            p = id_tok.split(".")[1]
            p += "=" * (-len(p) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p).decode("utf-8"))
            oa = claims.get("https://api.openai.com/auth") or {}
            pt = oa.get("chatgpt_plan_type")
            if isinstance(pt, str) and pt.strip():
                plan_type = pt.strip().lower()
        except Exception:
            pass
    return mt, plan_type


def _is_default_codex_account(acct):
    if acct.get("name") == "oai":
        return True
    d = acct.get("config_dir") or ""
    return bool(d and os.path.realpath(os.path.expanduser(d)) == os.path.realpath(os.path.expanduser("~/.codex")))


def _merge_codex_live(acct, cached_entry):
    """Merge fresher oai-live.json reading while preserving authoritative tier from auth.json / wham/usage."""
    e = dict(cached_entry or {})
    cached_read = float(e.get("read_at") or e.get("fetched") or 0)
    cached_tier = e.get("tier")
    _auth_mt, auth_plan = _codex_auth_meta(acct.get("config_dir"))
    if _is_default_codex_account(acct):
        live = _read_json(_oai_live_path())
        if isinstance(live, dict) and live.get("limits") is not None:
            live_read = float(live.get("read_at") or live.get("fetched") or 0)
            if live_read > cached_read:
                merged = dict(live)
                merged["tier"] = auth_plan or cached_tier or merged.get("tier")
                e = merged
    if auth_plan:
        e["tier"] = auth_plan
    return e


def _fetch_codex_wham(config_dir, *, urlopen_fn=None):
    """Query Codex wham/usage using the account's current access_token (read-only; never refreshes tokens)."""
    auth_path = os.path.join(os.path.expanduser(config_dir or ""), "auth.json")
    raw = _read_json(auth_path) or {}
    tokens = raw.get("tokens") or {}
    access_token = tokens.get("access_token")
    if not access_token:
        return {"error": "not signed in"}
    req = urllib.request.Request(
        CODEX_USAGE_URL,
        headers={
            "Authorization": "Bearer " + access_token,
            "chatgpt-account-id": tokens.get("account_id") or "",
            "User-Agent": "switchboard-usage/1.0",
            "Accept": "application/json",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    try:
        with opener(req, timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": f"http {e.code}", "idle": e.code in (401, 403)}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"error": str(e)[:60]}
    limits = []
    rl = data.get("rate_limit") or {}
    for key in ("primary_window", "secondary_window"):
        win = rl.get(key)
        if win:
            limits.append({
                "label": _window_label((win.get("limit_window_seconds") or 0) // 60),
                "used": win.get("used_percent") or 0,
                "resets": win.get("reset_at"),
                "scoped": False,
            })
    c = data.get("credits") or {}
    cred_bal = "unlimited" if c.get("unlimited") else c.get("balance")
    return {"limits": limits, "tier": data.get("plan_type"), "credits": cred_bal}


def refresh_codex(account_name=None, *, force=False, now_s=None, urlopen_fn=None):
    """Refresh Codex account(s) from wham/usage when auth.json or oai-live.json updated, or force=True."""
    now_ep = time.time() if now_s is None else float(now_s)
    now_m = time.monotonic()
    refreshed = []
    with _CODEX_POLL_LOCK:
        cache = _read_json(USAGE) or {}
        plans = cache.get("plans") if isinstance(cache.get("plans"), dict) else {}
        live = _read_json(_oai_live_path()) if os.path.exists(_oai_live_path()) else None
        live_read = float((live or {}).get("read_at") or 0)
        changed = False
        for a in discovery.accounts():
            if a.get("kind") != "codex":
                continue
            name = a["name"]
            if account_name and name != account_name:
                continue
            old = plans.get(name) if isinstance(plans.get(name), dict) else {}
            fetched = float(old.get("fetched") or old.get("read_at") or 0)
            auth_mt, _ = _codex_auth_meta(a.get("config_dir"))
            is_def = _is_default_codex_account(a)
            need = bool(force)
            if not need and auth_mt > fetched:
                need = True
            if not need and is_def and live_read > fetched:
                need = True
            if not need:
                continue
            last_try = _LAST_CODEX_DIRECT_POLL.get(name, 0.0)
            if not force and last_try and (now_m - last_try) < CODEX_CHANGE_COOLDOWN_S:
                continue
            _LAST_CODEX_DIRECT_POLL[name] = now_m
            got = _fetch_codex_wham(a.get("config_dir"), urlopen_fn=urlopen_fn)
            if "limits" in got:
                entry = dict(got, fetched=now_ep, read_at=now_ep)
                plans[name] = entry
                changed = True
                refreshed.append(name)
                if is_def:
                    try:
                        _write_json_atomic(_oai_live_path(), dict(entry))
                    except OSError:
                        pass
            elif "error" in got and force:
                plans[name] = dict(old, fetched=now_ep, error=got["error"], idle=bool(got.get("idle")))
                changed = True
        if changed:
            cache["plans"] = plans
            try:
                _write_json_atomic(USAGE, cache)
            except OSError:
                pass
    return refreshed


def usage():
    """Per account: each token limit as % used and when it resets (a window past its reset reads 0%)."""
    cache = (_read_json(USAGE) or {}).get("plans", {})
    if not isinstance(cache, dict):
        cache = {}
    now = time.time()
    out = {}
    for a in discovery.accounts():
        e = cache.get(a["name"], {})
        if a["kind"] == "codex":
            e = _merge_codex_live(a, e)
        limits = []
        for l in e.get("limits", []):
            key, label = LABELS.get(l.get("label"), (str(l.get("label")).lower(), str(l.get("label"))))
            past = bool(l.get("resets")) and l["resets"] < now
            limits.append({"key": key, "label": label,
                           "used": 0 if past else max(0, min(100, int(round(l.get("used") or 0)))),
                           "resets": iso_from_epoch(l["resets"]) if l.get("resets") and not past else None})
        order = {"session": 0, "weekly": 1, "fable": 2}
        limits.sort(key=lambda l: order.get(l["key"], 9))
        read_at = e.get("read_at") or e.get("fetched")
        if a["kind"] == "antigravity":  # what agy reports is left, extra usage credits, and the last time its quota ran out
            from . import antigravity, credits
            hit = antigravity.quota_hit(a.get("config_dir"))
            cred = credits.reading(a["name"], a.get("config_dir"), now_s=now)
            # what is left, as agy itself reports it (`agy -p "/usage"`): the Gemini group is this account's own
            # session and weekly limit. The subscription has a second pair for Claude and GPT models run through
            # agy; no agent here uses them, so that pair is shown only once something has been used from it.
            subs, sub_at = antigravity.subscription_usage(a.get("config_dir"))
            own_subs = []
            for l in subs or []:
                own = "gemini" in l["group"].lower()
                if own:
                    own_subs.append(l)
                elif l["left"] >= 100:
                    continue
                name = {"session": "Session (5h)", "weekly": "Weekly"}.get(l["window"], l["window"])
                limits.append({"key": l["window"] if own else "other_" + l["window"],
                               "label": name if own else f"{l['group']}: {name}",
                               "used": 100 - l["left"], "resets": l["resets"]})
            limits.sort(key=lambda l: {"session": 0, "weekly": 1}.get(l["key"], 9))
            if subs:
                read_at = sub_at
            if hit and hit["resets"] > now:
                # A live /usage reading showing Gemini room OR a live /credits reading with remaining > 0 taken after
                # the 429 supersedes the earlier log hit.
                cred_ok = bool(cred and (cred.get("remaining") or 0) > 0
                               and (cred.get("read_at_epoch") or 0) > hit["at"])
                recovered = cred_ok or (bool(own_subs) and bool(sub_at) and sub_at > hit["at"]
                                        and all(l["left"] > 0 for l in own_subs))
                out_now = not recovered and now - hit["at"] < QUOTA_FRESH_S  # agents retry: a hit this recent means it is still out
                if out_now or not subs:  # with a live reading, an old failure says nothing the limits do not
                    limits.append({"key": "quota", "label": "Quota ran out "
                                   + time.strftime("%a %H:%M", time.localtime(hit["at"]))
                                   + ("" if out_now else " (no failure since)"),
                                   "used": 100 if out_now else None, "resets": iso_from_epoch(hit["resets"])})
                    read_at = now
        out[a["name"]] = {"tier": e.get("tier"), "limits": limits,
                          "read_at": iso_from_epoch(read_at) if read_at else None,
                          "stale": bool(read_at) and now - read_at > STALE_S, "error": e.get("error")}
        if a["kind"] == "antigravity" and cred is not None:
            out[a["name"]]["credits"] = cred
        if a["kind"] == "antigravity":  # Colab compute units are bought on the same Google account (colab.py)
            from . import colab
            cu = colab.reading()
            if cu:
                out[a["name"]]["colab"] = dict(cu, read_at=iso_from_epoch(cu["read_at"]),
                                               changed_at=iso_from_epoch(cu["changed_at"]) if cu.get("changed_at") else None)
    return out


def poll():
    """Run SB_USAGE_POLL, if set, and refresh Codex accounts whose auth.json or oai-live.json updated."""
    cmd = os.environ.get("SB_USAGE_POLL")
    if cmd:
        try:
            subprocess.run(shlex.split(cmd), capture_output=True, timeout=90)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        refresh_codex(force=False)
    except Exception:
        pass


def poll_if_changed():
    """Fast background check (runs every 15s): only queries wham/usage if auth.json or oai-live.json updated."""
    try:
        refresh_codex(force=False)
    except Exception:
        pass
