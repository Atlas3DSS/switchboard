"""Cross-provider, cross-account token-rate & verified-progress aggregation (read-only transcript scan).

Aggregates hourly / 2-hour windows of output_tokens, uncached_input_tokens, cache_read_tokens, and
output_tokens/step per project and per account across all configured providers (Antigravity, Codex,
Claude) with explicit `provider_coverage` (flagging PARTIAL whenever any configured account or
transcript is unreadable instead of silently showing 0), paired side-by-side with verified progress
counters (sb attest receipts, sb queue done completions, completed sb run GPU jobs).
"""
import glob
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from . import discovery
from .store import epoch, iso_from_epoch

PROVIDERS = ("antigravity", "codex", "claude")
_CACHE_LOCK = threading.Lock()
_CACHE = {}
CACHE_TTL_S = 15.0


def _ts_epoch(val):
    if not val:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    t = epoch(val)
    return t if t else None


def _round_rate(out_tok, steps):
    return round(out_tok / steps, 1) if steps else 0.0


def _empty_metrics():
    return {
        "output_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "steps": 0,
        "attest_receipts": 0,
        "queue_done": 0,
        "gpu_jobs_done": 0,
    }


def _finalize_metrics(m):
    return {
        "output_tokens": m["output_tokens"],
        "uncached_input_tokens": m["uncached_input_tokens"],
        "cache_read_tokens": m["cache_read_tokens"],
        "steps": m["steps"],
        "output_tokens_per_step": _round_rate(m["output_tokens"], m["steps"]),
        "attest_receipts": m["attest_receipts"],
        "queue_done": m["queue_done"],
        "gpu_jobs_done": m["gpu_jobs_done"],
    }


def _session_maps(store):
    """Map real transcript paths and session IDs to authoritative (agent, project, provider, account)."""
    by_path = {}
    by_sid = {}
    cwd_to_proj = {}
    try:
        for r in store.q("SELECT agent, project, path, session_id, provider FROM memory_sessions"):
            info = (r.get("agent"), r.get("project") or "unassigned", r.get("provider"), None)
            if r.get("path"):
                by_path[os.path.realpath(r["path"])] = info
            if r.get("session_id"):
                by_sid[r["session_id"]] = info
    except sqlite3.OperationalError:
        pass
    try:
        for a in store.q("SELECT id, project, provider, account, session_id, cwd FROM agents"):
            proj = a.get("project") or "unassigned"
            if a.get("cwd") and proj != "unassigned":
                cwd_to_proj[os.path.realpath(a["cwd"])] = proj
            info = (a["id"], proj, a.get("provider"), a.get("account"))
            if a.get("session_id"):
                by_sid[a["session_id"]] = info
                p = discovery.transcript_path(a.get("provider"), a["session_id"], a.get("account"))
                if p:
                    by_path[os.path.realpath(p)] = info
    except sqlite3.OperationalError:
        pass
    return by_path, by_sid, cwd_to_proj


def _resolve_project_from_cwd(hub, cwd, cwd_to_proj):
    if not cwd:
        return "unassigned"
    rp = os.path.realpath(cwd) if os.path.exists(cwd) else cwd
    if rp in cwd_to_proj:
        return cwd_to_proj[rp]
    for base, proj in sorted(cwd_to_proj.items(), key=lambda kv: -len(kv[0])):
        if rp == base or rp.startswith(base.rstrip("/") + "/"):
            return proj
    if hub is not None and hasattr(hub, "project_for"):
        try:
            p = hub.project_for(cwd)
            if p and p != "unsorted":
                return p
        except Exception:
            pass
    return "unassigned"


def _scan_antigravity(path, start_s, end_s):
    """Return (events, cwd_hint, parse_errors) where events = [(ts, out, uncached_in, cache_read)]."""
    events = []
    parse_errors = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"PLANNER_RESPONSE"' not in line and '"CHECKPOINT"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            typ = r.get("type")
            if typ not in ("PLANNER_RESPONSE", "CHECKPOINT"):
                continue
            ts = _ts_epoch(r.get("created_at"))
            if ts is None or ts < start_s or ts > end_s:
                continue
            uncached_in = max(0, int(r.get("input_tokens") or 0))
            cache_read = max(0, int(r.get("cache_read_tokens") or 0))
            out_tok = max(0, int(r.get("output_tokens") or 0))
            if typ == "PLANNER_RESPONSE" or (out_tok + uncached_in) > 0:
                events.append((ts, out_tok, uncached_in, cache_read))
    return events, None, parse_errors


def _scan_codex(path, start_s, end_s):
    """Return (events, cwd_hint, parse_errors) from a Codex rollout without double-counting token_usage_record/token_count."""
    tur_events = []
    seen_resp = set()
    tc_events = []
    last_tot = None
    cwd_hint = None
    parse_errors = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"session_meta"' not in line and '"token_usage_record"' not in line and '"token_count"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            t = e.get("type")
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            if t == "session_meta":
                cwd_hint = p.get("cwd") or cwd_hint
                continue
            ts = _ts_epoch(e.get("timestamp"))
            if t == "token_usage_record":
                rid = p.get("response_id")
                if rid and rid in seen_resp:
                    continue
                if rid:
                    seen_resp.add(rid)
                u = p.get("usage") if isinstance(p.get("usage"), dict) else {}
                if not u or ts is None or ts < start_s or ts > end_s:
                    continue
                inp = max(0, int(u.get("input_tokens") or 0))
                cr = max(0, int(u.get("cached_input_tokens") or 0))
                out_tok = max(0, int(u.get("output_tokens") or 0))
                tur_events.append((ts, out_tok, max(0, inp - cr), cr))
            elif t == "event_msg" and p.get("type") == "token_count":
                info = p.get("info") if isinstance(p.get("info"), dict) else {}
                tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None
                last = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
                if not last:
                    continue
                tot_sig = (tot.get("input_tokens"), tot.get("output_tokens"), tot.get("cached_input_tokens")) if tot else None
                if tot_sig is not None and tot_sig == last_tot:
                    continue
                if tot_sig is not None:
                    last_tot = tot_sig
                if ts is None or ts < start_s or ts > end_s:
                    continue
                inp = max(0, int(last.get("input_tokens") or 0))
                cr = max(0, int(last.get("cached_input_tokens") or 0))
                out_tok = max(0, int(last.get("output_tokens") or 0))
                tc_events.append((ts, out_tok, max(0, inp - cr), cr))
    return (tur_events if tur_events else tc_events), cwd_hint, parse_errors


def _scan_claude(path, start_s, end_s):
    """Return (events, cwd_hint, parse_errors) from a Claude Code JSONL, deduping streamed chunks per message id."""
    by_mid = {}
    anon = []
    cwd_hint = None
    parse_errors = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"assistant"' not in line and '"cwd"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not cwd_hint and e.get("cwd"):
                cwd_hint = e.get("cwd")
            if e.get("isSidechain") or e.get("type") != "assistant":
                continue
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            if msg.get("model") == "<synthetic>":
                continue
            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if not u:
                continue
            ts = _ts_epoch(e.get("timestamp"))
            if ts is None or ts < start_s or ts > end_s:
                continue
            inp = max(0, int(u.get("input_tokens") or 0))
            cw = max(0, int(u.get("cache_creation_input_tokens") or 0))
            cr = max(0, int(u.get("cache_read_input_tokens") or 0))
            out_tok = max(0, int(u.get("output_tokens") or 0))
            rec = (ts, out_tok, inp + cw, cr)
            mid = msg.get("id")
            if mid:
                prev = by_mid.get(mid)
                if prev is None or out_tok >= prev[1]:
                    by_mid[mid] = rec
            else:
                anon.append(rec)
    return list(by_mid.values()) + anon, cwd_hint, parse_errors


def _discover_provider_files(prov, cfg_dir, cutoff_s):
    """List recent transcript files under one account's config_dir (read-only, bounded by mtime)."""
    base = glob.escape(cfg_dir)
    if prov == "antigravity":
        pat = os.path.join(base, "brain", "*", ".system_generated", "logs", "transcript.jsonl")
    elif prov == "codex":
        pat = os.path.join(base, "sessions", "*", "*", "*", "rollout-*.jsonl")
    elif prov == "claude":
        pat = os.path.join(base, "projects", "*", "*.jsonl")
    else:
        return []
    out = []
    for p in glob.glob(pat):
        try:
            st = os.stat(p)
            if st.st_mtime >= cutoff_s - 3600:
                out.append(p)
        except OSError:
            out.append(p)  # surface unreadable file in coverage accounting
    return out


def _sid_from_path(prov, path):
    if prov == "antigravity":
        # .../brain/<uuid>/.system_generated/logs/transcript.jsonl
        parts = os.path.normpath(path).split(os.sep)
        if "brain" in parts:
            idx = parts.index("brain")
            if idx + 1 < len(parts):
                return parts[idx + 1]
    elif prov == "claude":
        return os.path.splitext(os.path.basename(path))[0]
    elif prov == "codex":
        base = os.path.splitext(os.path.basename(path))[0]
        # rollout-YYYY-MM-DDTHH-MM-SS-<uuid>
        if len(base) >= 36:
            return base[-36:]
    return None


def _progress_events(store, start_s, end_s):
    """Collect verified progress events [(kind, ts, project)] from hub.db inside [start_s, end_s]."""
    out = []
    start_iso = iso_from_epoch(max(0.0, start_s - 1.0))
    try:
        for r in store.q("SELECT project, at FROM attests WHERE ok=1 AND at>=?", (start_iso,)):
            ts = _ts_epoch(r.get("at"))
            if ts is not None and start_s <= ts <= end_s:
                out.append(("attest_receipts", ts, r.get("project") or "unassigned"))
    except sqlite3.OperationalError:
        pass
    try:
        for r in store.q("SELECT project, created_at FROM project_queue_events WHERE action='done' AND created_at>=?", (start_iso,)):
            ts = _ts_epoch(r.get("created_at"))
            if ts is not None and start_s <= ts <= end_s:
                out.append(("queue_done", ts, r.get("project") or "unassigned"))
    except sqlite3.OperationalError:
        pass
    try:
        for r in store.q(
            "SELECT project, finished_at FROM jobs "
            "WHERE state IN ('finished','done') AND (exit_code=0 OR exit_code IS NULL) "
            "AND gpu_mib IS NOT NULL AND gpu_mib > 0 AND finished_at>=?",
            (start_iso,),
        ):
            ts = _ts_epoch(r.get("finished_at"))
            if ts is not None and start_s <= ts <= end_s:
                out.append(("gpu_jobs_done", ts, r.get("project") or "unassigned"))
    except sqlite3.OperationalError:
        pass
    return out


def aggregate(hub, *, hours=24, bucket_hours=2, project=None, account=None, provider=None,
              now_s=None, accounts_override=None):
    """Aggregate cross-provider token rates + coupled verified-progress counters across [now - hours, now]."""
    store = hub.s if hasattr(hub, "s") else hub
    hours = max(1, min(int(hours or 24), 168))
    bucket_hours = max(1, min(int(bucket_hours or 2), 24))
    now_s = time.time() if now_s is None else float(now_s)
    bucket_s = bucket_hours * 3600
    # Align bucket end to the end of the current hour for clean human labels
    end_s = now_s
    start_s = end_s - hours * 3600

    # Prepare aligned bucket grid covering [start_s, end_s]
    first_edge = int(start_s // bucket_s) * bucket_s
    edges = []
    cur_edge = first_edge
    while cur_edge <= end_s:
        edges.append(cur_edge)
        cur_edge += bucket_s
    if not edges:
        edges = [int(start_s // bucket_s) * bucket_s]

    buckets = []
    for edge in edges:
        b_end = min(edge + bucket_s, end_s)
        dt0 = datetime.fromtimestamp(edge, tz=timezone.utc)
        dt1 = datetime.fromtimestamp(edge + bucket_s, tz=timezone.utc)
        buckets.append({
            "edge": edge,
            "start_at": iso_from_epoch(edge),
            "end_at": iso_from_epoch(b_end),
            "label": f"{dt0.strftime('%m-%d %H:00')}-{dt1.strftime('%H:00')}Z",
            "metrics": _empty_metrics(),
            "by_provider": {p: {"output_tokens": 0, "uncached_input_tokens": 0, "steps": 0} for p in PROVIDERS},
        })

    def bucket_for(ts):
        idx = int((ts - first_edge) // bucket_s)
        if 0 <= idx < len(buckets):
            return buckets[idx]
        return None

    accounts = list(accounts_override) if accounts_override is not None else discovery.accounts()
    by_path, by_sid, cwd_to_proj = _session_maps(store)

    cov = {
        p: {
            "provider": p,
            "status": "UNCONFIGURED",
            "accounts_configured": 0,
            "accounts_readable": 0,
            "accounts_unreadable": [],
            "files_scanned": 0,
            "files_unreadable": 0,
            "parse_errors": 0,
        }
        for p in PROVIDERS
    }

    # Discover files per configured account, deduplicating symlinked dirs by realpath
    discovered = {}  # realpath -> (path, prov, fallback_account, shared_root)
    root_accounts = {}  # (prov, real_dir) -> [account_names]
    for a in accounts:
        prov = a.get("kind")
        if prov not in cov:
            continue
        if provider and prov != provider:
            continue
        c = cov[prov]
        c["accounts_configured"] += 1
        cfg_dir = a.get("config_dir") or ""
        if not cfg_dir or not os.path.isdir(cfg_dir) or not os.access(cfg_dir, os.R_OK):
            c["accounts_unreadable"].append({"account": a.get("name"), "path": cfg_dir, "reason": "missing or unreadable dir"})
            continue
        c["accounts_readable"] += 1
        real_root = os.path.realpath(os.path.join(cfg_dir, "brain") if prov == "antigravity" else cfg_dir)
        root_accounts.setdefault((prov, real_root), []).append(a.get("name"))
        try:
            files = _discover_provider_files(prov, cfg_dir, start_s)
        except OSError as e:
            c["accounts_unreadable"].append({"account": a.get("name"), "path": cfg_dir, "reason": str(e)})
            continue
        for p in files:
            rp = os.path.realpath(p)
            if rp not in discovered:
                discovered[rp] = (p, prov, a.get("name"), (prov, real_root))

    # Include any active session transcript tracked in hub.db not already discovered on disk
    for rp, (aid, proj, prov, acct) in by_path.items():
        if prov not in cov or (provider and prov != provider) or rp in discovered:
            continue
        try:
            if os.path.isfile(rp) and os.stat(rp).st_mtime >= start_s - 3600:
                discovered[rp] = (rp, prov, acct or prov, None)
        except OSError:
            cov[prov]["files_unreadable"] += 1

    totals = _empty_metrics()
    by_proj = {}
    by_proj_provs = {}
    by_acct = {}
    by_acct_provs = {}
    by_acct_projs = {}

    scanners = {"antigravity": _scan_antigravity, "codex": _scan_codex, "claude": _scan_claude}
    for rp, (path, prov, fallback_acct, root_key) in discovered.items():
        try:
            events, cwd_hint, perrs = scanners[prov](path, start_s, end_s)
        except OSError:
            cov[prov]["files_unreadable"] += 1
            continue
        cov[prov]["files_scanned"] += 1
        cov[prov]["parse_errors"] += perrs
        if not events:
            continue
        meta = by_path.get(rp)
        if not meta:
            sid = _sid_from_path(prov, path)
            if sid:
                meta = by_sid.get(sid)
        if meta:
            _aid, proj, _p, acct = meta
            if not acct:
                shared = root_accounts.get(root_key, []) if root_key else []
                acct = f"{prov}-shared" if len(shared) > 1 else (fallback_acct or prov)
        else:
            proj = _resolve_project_from_cwd(hub, cwd_hint, cwd_to_proj)
            shared = root_accounts.get(root_key, []) if root_key else []
            acct = f"{prov}-shared" if len(shared) > 1 else (fallback_acct or prov)

        if project and proj != project:
            continue
        if account and acct != account:
            continue

        pm = by_proj.setdefault(proj, _empty_metrics())
        by_proj_provs.setdefault(proj, set()).add(prov)
        akey = (acct, prov)
        am = by_acct.setdefault(akey, _empty_metrics())
        by_acct_provs[akey] = prov
        by_acct_projs.setdefault(akey, set()).add(proj)

        for ts, out_tok, uncached_in, cache_read in events:
            b = bucket_for(ts)
            if b is None:
                continue
            for target in (totals, pm, am, b["metrics"]):
                target["output_tokens"] += out_tok
                target["uncached_input_tokens"] += uncached_in
                target["cache_read_tokens"] += cache_read
                target["steps"] += 1
            bp = b["by_provider"][prov]
            bp["output_tokens"] += out_tok
            bp["uncached_input_tokens"] += uncached_in
            bp["steps"] += 1

    # Add coupled verified-progress counters (not filtered by provider/account since jobs/queue/attests are project-scoped)
    for kind, ts, proj in _progress_events(store, start_s, end_s):
        if project and proj != project:
            continue
        b = bucket_for(ts)
        if b is None:
            continue
        totals[kind] += 1
        b["metrics"][kind] += 1
        pm = by_proj.setdefault(proj, _empty_metrics())
        pm[kind] += 1

    # Finalize explicit provider coverage status (never silently show 0 on unreadable provider/account)
    partial_reasons = []
    for p in PROVIDERS:
        c = cov[p]
        if provider and p != provider:
            c["status"] = "FILTERED"
            continue
        if c["accounts_configured"] == 0:
            c["status"] = "UNCONFIGURED"
        elif c["accounts_readable"] == 0:
            c["status"] = "UNAVAILABLE"
            partial_reasons.append(f"{p}: 0/{c['accounts_configured']} accounts readable")
        elif c["accounts_unreadable"] or c["files_unreadable"] > 0:
            c["status"] = "PARTIAL"
            if c["accounts_unreadable"]:
                names = ",".join(str(x.get("account") or "?") for x in c["accounts_unreadable"])
                partial_reasons.append(f"{p}: unreadable accounts ({names})")
            if c["files_unreadable"] > 0:
                partial_reasons.append(f"{p}: {c['files_unreadable']} unreadable transcript(s)")
        else:
            c["status"] = "OK"

    coverage_status = "PARTIAL" if partial_reasons else "COMPLETE"

    out_buckets = []
    for b in buckets:
        row = {
            "start_at": b["start_at"],
            "end_at": b["end_at"],
            "label": b["label"],
            **_finalize_metrics(b["metrics"]),
            "by_provider": {
                p: {**v, "output_tokens_per_step": _round_rate(v["output_tokens"], v["steps"])}
                for p, v in b["by_provider"].items()
            },
        }
        out_buckets.append(row)

    out_projects = sorted(
        [
            {"project": p, **_finalize_metrics(m), "providers": sorted(by_proj_provs.get(p, ()))}
            for p, m in by_proj.items()
        ],
        key=lambda x: (-x["output_tokens"], -x["attest_receipts"] - x["queue_done"] - x["gpu_jobs_done"], x["project"]),
    )

    out_accounts = sorted(
        [
            {
                "account": acct,
                "provider": prov,
                "output_tokens": m["output_tokens"],
                "uncached_input_tokens": m["uncached_input_tokens"],
                "cache_read_tokens": m["cache_read_tokens"],
                "steps": m["steps"],
                "output_tokens_per_step": _round_rate(m["output_tokens"], m["steps"]),
                "projects": sorted(by_acct_projs.get((acct, prov), ())),
            }
            for (acct, prov), m in by_acct.items()
        ],
        key=lambda x: (-x["output_tokens"], x["provider"], x["account"]),
    )

    return {
        "window": {
            "hours": hours,
            "bucket_hours": bucket_hours,
            "start_at": iso_from_epoch(start_s),
            "end_at": iso_from_epoch(end_s),
        },
        "filters": {"project": project, "account": account, "provider": provider},
        "coverage_status": coverage_status,
        "partial_reasons": partial_reasons,
        "provider_coverage": cov,
        "totals": _finalize_metrics(totals),
        "buckets": out_buckets,
        "by_project": out_projects,
        "by_account": out_accounts,
        "generated_at": iso_from_epoch(now_s),
    }


def cached_aggregate(hub, *, hours=24, bucket_hours=2, project=None, account=None, provider=None, fresh=False):
    key = (int(hours or 24), int(bucket_hours or 2), project or "", account or "", provider or "")
    now_s = time.time()
    if not fresh:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit and now_s - hit[0] < CACHE_TTL_S:
                return hit[1]
    res = aggregate(hub, hours=hours, bucket_hours=bucket_hours, project=project, account=account, provider=provider, now_s=now_s)
    with _CACHE_LOCK:
        if len(_CACHE) > 32:
            _CACHE.clear()
        _CACHE[key] = (now_s, res)
    return res
