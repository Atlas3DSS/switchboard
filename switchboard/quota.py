"""Deterministic per-account quota visibility, concurrency governor, and cross-account fan-out planner.

Reads per-account 5h/weekly headroom across all configured providers (Antigravity `agy -p "/usage"`,
Codex, Claude via `accounts.usage()`), ranks accounts by bottleneck headroom `min(session_left, weekly_left)`
(tie-breaking by weekly headroom, available slots, fewer active leases), enforces dynamic per-account
concurrency caps that taper down to 1 slot to drain accounts gracefully to 0% remaining (100% used) without
early hard cuts, spills fan-out leases across healthy sibling accounts (single-provider or multi-provider pools),
and emits deterministic `PAUSE_AND_CHECKPOINT` + `backoff_seconds` guidance when all accounts are exhausted or in HTTP 429 cooldown.
"""
import math
import threading
import time
import uuid

from . import accounts as acct_mod
from . import discovery, handoff, provider_ban
from .store import epoch, iso_from_epoch

DEFAULT_MAX_PER_ACCOUNT = 4
MIN_MAX_PER_ACCOUNT = 1
MAX_MAX_PER_ACCOUNT = 12
THROTTLE_SESSION_PCT = 70
CAUTION_SESSION_PCT = 80
DRAIN_WEEKLY_PCT = 90
PAUSE_SESSION_PCT = 100
PAUSE_WEEKLY_PCT = 100
DEFAULT_LEASE_TTL_S = 600
MAX_LEASE_TTL_S = 3600
DEFAULT_429_COOLDOWN_S = 180
MAX_429_COOLDOWN_S = 5 * 3600
ENV_HINT_KEYS = ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "HERMES_HOME")
POOL_PROVIDERS = ("antigravity", "codex")


def parse_providers(providers=None, provider=None, *, hub=None, reject_banned=False, action="quota"):
    """Normalize provider/providers args into a tuple of provider names, or None (all non-banned CLI providers)."""
    if reject_banned:
        provider_ban.check_providers(providers, hub, provider=provider, action=action)
    raw = providers if providers is not None else provider
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        toks = [provider_ban.normalize_provider(x) for x in raw.split(",") if x.strip()]
    else:
        toks = [provider_ban.normalize_provider(x) for x in raw if str(x).strip()]
    if not toks or "any" in toks or "all" in toks:
        return provider_ban.filter_allowed(POOL_PROVIDERS, hub)
    seen = []
    for t in toks:
        if t in discovery.AGENT_CLIS and t not in seen:
            seen.append(t)
    return tuple(seen) if seen else None


def _bottleneck_left(s_left, w_left):
    """Bottleneck remaining headroom % combining 5h session and weekly limits."""
    if s_left is not None and w_left is not None:
        return min(s_left, w_left)
    if w_left is not None:
        return w_left
    if s_left is not None:
        return s_left
    return 50


def _rank_key(r):
    """Deterministic highest-available-resource ranking at spawn/lease time:
    READY before THROTTLE -> highest bottleneck headroom min(5h_left, wk_left) -> highest weekly_left ->
    most available slots -> fewest active leases -> name."""
    return (
        0 if r["status"] == "READY" else 1,
        -(r["bottleneck_left_pct"] if r.get("bottleneck_left_pct") is not None else 50),
        -(r["weekly_left_pct"] if r.get("weekly_left_pct") is not None else 50),
        -r["available_slots"],
        r["active_slots"],
        r["name"],
    )


class QuotaGovernor:
    """In-hub thread-safe concurrency lease & 429 backoff governor across configured accounts."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._leases = {}    # lease_id -> dict
        self._backoffs = {}  # account -> dict

    def wait_for_slot(self, timeout_s=1.0):
        """Block cleanly until a sibling releases a lease (or timeout_s elapses)."""
        with self._cond:
            self._cond.wait(timeout=max(0.05, min(float(timeout_s), 5.0)))

    def _prune(self, now_s):
        for lid in [k for k, v in self._leases.items() if v["expires_epoch"] <= now_s]:
            self._leases.pop(lid, None)
        for acct in [k for k, v in self._backoffs.items() if v["until_epoch"] <= now_s]:
            self._backoffs.pop(acct, None)

    def _active_counts(self, now_s):
        counts = {}
        for v in self._leases.values():
            if v["expires_epoch"] > now_s:
                counts[v["account"]] = counts.get(v["account"], 0) + 1
        return counts

    def active_leases(self, now_s=None):
        now_s = time.time() if now_s is None else float(now_s)
        with self._lock:
            self._prune(now_s)
            return [
                {k: v for k, v in row.items() if k != "expires_epoch"}
                for row in sorted(self._leases.values(), key=lambda r: r["created_at"])
            ]

    def _refresh_providers(self, provs=None, hub=None):
        want = set(provider_ban.filter_allowed(provs if provs else POOL_PROVIDERS, hub))
        if "antigravity" in want:
            from . import antigravity
            for a in discovery.accounts():
                if a["kind"] == "antigravity":
                    try:
                        antigravity.subscription_usage(a.get("config_dir"), force=True)
                    except Exception:
                        pass
        if want & {"claude", "codex"}:
            acct_mod.poll()

    def _account_env_hint(self, account_name, provider):
        try:
            raw = discovery.account_env(account_name, provider) or {}
        except Exception:
            return {}
        return {k: raw[k] for k in ENV_HINT_KEYS if raw.get(k)}

    def _evaluate_account(self, a, u, *, active_slots, backoff, parked, banned=False, base_cap, now_s):
        limits = (u or {}).get("limits") or []
        sess = next((l for l in limits if l.get("key") == "session"), None)
        week = next((l for l in limits if l.get("key") == "weekly"), None)
        qhit = next((l for l in limits if l.get("key") == "quota" and l.get("used") == 100), None)

        s_used = int(sess["used"]) if sess and sess.get("used") is not None else None
        w_used = int(week["used"]) if week and week.get("used") is not None else None
        s_left = (100 - s_used) if s_used is not None else None
        w_left = (100 - w_used) if w_used is not None else None
        b_left = _bottleneck_left(s_left, w_left)
        s_resets = sess.get("resets") if sess else None
        w_resets = week.get("resets") if week else None
        cred = (u or {}).get("credits") or {}
        cred_rem = cred.get("remaining")

        exhausted = bool(qhit) or (s_used is not None and s_used >= 100) or (w_used is not None and w_used >= 100)
        bo_s = max(0, int(math.ceil(backoff["until_epoch"] - now_s))) if backoff else 0

        reset_s = None
        for r_iso in (qhit.get("resets") if qhit else None, s_resets, w_resets):
            ep = epoch(r_iso) if r_iso else 0
            if ep > now_s:
                cand = int(math.ceil(ep - now_s))
                reset_s = cand if reset_s is None else min(reset_s, cand)

        # Compute dynamic concurrency cap & deterministic status
        if banned:
            cap, status, why = 0, "BANNED", provider_ban.ban_message(a.get("kind"), action="quota")
            wait_s = None
        elif parked:
            cap, status, why = 0, "PARKED", "account is parked in handoff settings"
            wait_s = None
        elif bo_s > 0:
            cap, status, why = 0, "BACKOFF_429", f"429 cooldown active ({backoff.get('reason') or 'rate limited'})"
            wait_s = bo_s
        elif exhausted:
            cap, status, why = 0, "EXHAUSTED", "quota exhausted"
            wait_s = reset_s or DEFAULT_429_COOLDOWN_S
        elif s_used is not None and s_used >= PAUSE_SESSION_PCT:
            cap, status, why = 0, "PAUSE_AND_CHECKPOINT", f"5h session at {s_used}% (>= {PAUSE_SESSION_PCT}% safety floor)"
            wait_s = reset_s or DEFAULT_429_COOLDOWN_S
        elif w_used is not None and w_used >= PAUSE_WEEKLY_PCT:
            cap, status, why = 0, "PAUSE_AND_CHECKPOINT", f"weekly usage at {w_used}% (>= {PAUSE_WEEKLY_PCT}% safety floor)"
            wait_s = reset_s or DEFAULT_429_COOLDOWN_S
        elif s_used is not None and s_used >= CAUTION_SESSION_PCT:
            cap, status, why = 1, "THROTTLE", f"5h session at {s_used}% (draining gracefully to 0%, capped to 1 slot)"
            wait_s = 0
        elif w_used is not None and w_used >= DRAIN_WEEKLY_PCT:
            cap, status, why = 1, "THROTTLE", f"weekly usage at {w_used}% (draining gracefully to 0%, capped to 1 slot)"
            wait_s = 0
        elif s_used is not None and s_used >= THROTTLE_SESSION_PCT:
            cap = min(base_cap, max(2, base_cap // 2))
            status, why = "THROTTLE", f"5h session at {s_used}% (throttled to {cap} slots)"
            wait_s = 0
        else:
            cap, status, why = base_cap, "READY", "healthy headroom"
            wait_s = 0

        avail = max(0, cap - active_slots)
        return {
            "name": a["name"],
            "provider": a["kind"],
            "config_dir": a.get("config_dir") or "",
            "status": status,
            "reason": why,
            "session_used_pct": s_used,
            "session_left_pct": s_left,
            "session_resets": s_resets,
            "weekly_used_pct": w_used,
            "weekly_left_pct": w_left,
            "weekly_resets": w_resets,
            "bottleneck_left_pct": b_left,
            "quota_exhausted": exhausted,
            "credits_remaining": cred_rem,
            "read_at": (u or {}).get("read_at"),
            "stale": bool((u or {}).get("stale")),
            "error": (u or {}).get("error"),
            "active_slots": active_slots,
            "max_concurrency": cap,
            "available_slots": avail,
            "backoff_seconds": wait_s,
            "limits": limits,
        }

    def snapshot(self, hub=None, *, provider=None, providers=None, refresh=False,
                 max_per_account=DEFAULT_MAX_PER_ACCOUNT, now_s=None,
                 usage_override=None, accounts_override=None):
        provs = parse_providers(providers=providers, provider=provider, hub=hub, reject_banned=False)
        banned_set = provider_ban.banned_providers(hub)
        if refresh and usage_override is None:
            self._refresh_providers(provs, hub=hub)
        now_s = time.time() if now_s is None else float(now_s)
        base_cap = max(MIN_MAX_PER_ACCOUNT, min(int(max_per_account or DEFAULT_MAX_PER_ACCOUNT), MAX_MAX_PER_ACCOUNT))
        store = hub.s if (hub is not None and hasattr(hub, "s")) else hub
        parked_set = set((handoff.settings(store).get("parked") or [])) if store is not None else set()
        raw_accounts = list(accounts_override) if accounts_override is not None else discovery.accounts()
        use_map = usage_override if usage_override is not None else acct_mod.usage()

        with self._lock:
            self._prune(now_s)
            active = self._active_counts(now_s)
            backoffs = dict(self._backoffs)
            leases = [
                {k: v for k, v in row.items() if k != "expires_epoch"}
                for row in sorted(self._leases.values(), key=lambda r: r["created_at"])
                if not provs or row["provider"] in provs
            ]

        rows = []
        for a in raw_accounts:
            kind = a.get("kind")
            if kind not in discovery.AGENT_CLIS:
                continue
            if provs and kind not in provs:
                continue
            if not provs and provider_ban.normalize_provider(kind) in banned_set:
                continue
            rows.append(self._evaluate_account(
                a, use_map.get(a["name"]),
                active_slots=active.get(a["name"], 0),
                backoff=backoffs.get(a["name"]),
                parked=a["name"] in parked_set,
                banned=provider_ban.normalize_provider(kind) in banned_set,
                base_cap=base_cap,
                now_s=now_s,
            ))

        eligible = [r for r in rows if r["max_concurrency"] > 0]
        open_accts = sorted([r for r in eligible if r["available_slots"] > 0], key=_rank_key)
        total_cap = sum(r["max_concurrency"] for r in eligible)
        total_avail = sum(r["available_slots"] for r in eligible)
        best = open_accts[0]["name"] if open_accts else None
        best_prov = open_accts[0]["provider"] if open_accts else None
        plabel = ",".join(provs) if provs else "all"

        if total_cap == 0:
            waits = [r["backoff_seconds"] for r in rows if r["backoff_seconds"] and r["backoff_seconds"] > 0]
            bo_s = min(waits) if waits else DEFAULT_429_COOLDOWN_S
            action = "PAUSE_AND_CHECKPOINT"
            guidance = (
                f"All configured accounts ({plabel}) are near/at quota or in 429 cooldown. "
                f"Checkpoint completed work now, do not launch more workers, and back off {bo_s}s before re-checking `sb quota --refresh`."
            )
        elif total_avail == 0:
            bo_s = 15
            action = "WAIT_SLOTS"
            guidance = (
                f"All {total_cap} governed concurrency slots ({plabel}) are currently leased. "
                "Wait ~15s for active workers to release slots instead of bursting into 429."
            )
        else:
            bo_s = 0
            any_constrained = any(r["status"] != "READY" for r in rows)
            if len(open_accts) > 1 or any_constrained:
                action = "SPILL_ACROSS_ACCOUNTS" if len(open_accts) > 1 else "THROTTLE"
            else:
                action = "PROCEED"
            names = ", ".join(
                f"{r['name']}({r['available_slots']}/{r['max_concurrency']}, min_left={r['bottleneck_left_pct']}%)"
                for r in open_accts
            )
            guidance = f"Distribute work across: {names}. Lease slots via `sb quota lease` or run via `sb spawn`/`sb sweep`."

        return {
            "ts": iso_from_epoch(now_s),
            "provider": provider,
            "providers": list(provs) if provs else None,
            "banned_providers": sorted(banned_set),
            "thresholds": {
                "throttle_session_pct": THROTTLE_SESSION_PCT,
                "caution_session_pct": CAUTION_SESSION_PCT,
                "drain_weekly_pct": DRAIN_WEEKLY_PCT,
                "pause_session_pct": PAUSE_SESSION_PCT,
                "pause_weekly_pct": PAUSE_WEEKLY_PCT,
                "max_per_account": base_cap,
            },
            "accounts": rows,
            "active_leases": leases,
            "recommendation": {
                "action": action,
                "best_account": best,
                "best_provider": best_prov,
                "eligible_accounts": [r["name"] for r in eligible],
                "total_capacity": total_cap,
                "total_available_slots": total_avail,
                "backoff_seconds": bo_s,
                "guidance": guidance,
            },
        }

    def plan(self, hub=None, *, tasks=1, provider=None, providers=None,
             max_per_account=DEFAULT_MAX_PER_ACCOUNT, exclude=None, refresh=False, now_s=None,
             usage_override=None, accounts_override=None):
        """Deterministically allocate `tasks` across healthy accounts ranked by bottleneck headroom."""
        provs = parse_providers(
            providers=providers, provider=provider or "antigravity",
            hub=hub, reject_banned=True, action="sb quota plan",
        )
        n_tasks = max(1, min(int(tasks or 1), 500))
        excl = {str(x).strip() for x in (exclude or []) if str(x).strip()}
        snap = self.snapshot(
            hub, providers=provs, refresh=refresh, max_per_account=max_per_account,
            now_s=now_s, usage_override=usage_override, accounts_override=accounts_override,
        )
        eligible = [r for r in snap["accounts"] if r["max_concurrency"] > 0 and r["name"] not in excl]
        skipped = [
            {"account": r["name"], "provider": r["provider"],
             "status": "EXCLUDED" if r["name"] in excl else r["status"],
             "reason": "excluded by caller" if r["name"] in excl else r["reason"],
             "backoff_seconds": r["backoff_seconds"]}
            for r in snap["accounts"] if r["max_concurrency"] == 0 or r["name"] in excl
        ]
        if not eligible:
            waits = [s["backoff_seconds"] for s in skipped if s.get("backoff_seconds")]
            bo_s = min(waits) if waits else DEFAULT_429_COOLDOWN_S
            return {
                "ok": False,
                "providers": list(provs or ()),
                "tasks": n_tasks,
                "action": "PAUSE_AND_CHECKPOINT",
                "backoff_seconds": bo_s,
                "wave_concurrency": 0,
                "waves": 0,
                "allocations": [],
                "task_assignments": [],
                "skipped_accounts": skipped,
                "guidance": (
                    f"Zero eligible accounts ({','.join(provs or ())}) have headroom right now. "
                    f"Checkpoint state and back off {bo_s}s before retrying."
                ),
            }

        ordered = sorted(eligible, key=_rank_key)
        # Round-robin cycle weighted by per-account safe concurrency, ordered by bottleneck headroom
        cycle = []
        max_c = max(r["max_concurrency"] for r in ordered)
        for slot_i in range(max_c):
            for r in ordered:
                if slot_i < r["max_concurrency"]:
                    cycle.append((r["name"], r["provider"]))

        assignments = [cycle[i % len(cycle)][0] for i in range(n_tasks)]
        counts = {r["name"]: 0 for r in ordered}
        for acct_name in assignments:
            counts[acct_name] += 1

        wave_conc = sum(r["max_concurrency"] for r in ordered)
        allocs = [
            {
                "account": r["name"],
                "provider": r["provider"],
                "assigned_tasks": counts[r["name"]],
                "max_concurrency": r["max_concurrency"],
                "available_slots": r["available_slots"],
                "session_used_pct": r["session_used_pct"],
                "weekly_used_pct": r["weekly_used_pct"],
                "bottleneck_left_pct": r["bottleneck_left_pct"],
                "status": r["status"],
                "config_dir": r["config_dir"],
                "env_hint": self._account_env_hint(r["name"], r["provider"]),
            }
            for r in ordered if counts[r["name"]] > 0
        ]
        action = "SPILL_ACROSS_ACCOUNTS" if len(allocs) > 1 else ("THROTTLE" if ordered[0]["status"] != "READY" else "PROCEED")
        return {
            "ok": True,
            "providers": list(provs or ()),
            "tasks": n_tasks,
            "action": action,
            "backoff_seconds": 0,
            "wave_concurrency": wave_conc,
            "waves": int(math.ceil(n_tasks / max(1, wave_conc))),
            "allocations": allocs,
            "task_assignments": assignments,
            "skipped_accounts": skipped,
            "guidance": (
                f"Run {n_tasks} task(s) in {int(math.ceil(n_tasks / max(1, wave_conc)))} wave(s) "
                f"(max {wave_conc} concurrent across {len(allocs)} account(s)): "
                + ", ".join(f"{a['account']}={a['assigned_tasks']} (min_left={a['bottleneck_left_pct']}%, cap {a['max_concurrency']})" for a in allocs)
            ),
        }

    def lease(self, hub=None, *, provider=None, providers=None, count=1,
              max_per_account=DEFAULT_MAX_PER_ACCOUNT, ttl_s=DEFAULT_LEASE_TTL_S,
              exclude=None, holder="owner", now_s=None,
              usage_override=None, accounts_override=None):
        """Atomically grant up to `count` concurrency-governed account slot leases ranked by bottleneck headroom."""
        provs = parse_providers(
            providers=providers, provider=provider or "antigravity",
            hub=hub, reject_banned=True, action="sb quota lease",
        )
        banned_set = provider_ban.banned_providers(hub)
        want = max(1, min(int(count or 1), 32))
        ttl = max(30, min(int(ttl_s or DEFAULT_LEASE_TTL_S), MAX_LEASE_TTL_S))
        excl = {str(x).strip() for x in (exclude or []) if str(x).strip()}
        now_s = time.time() if now_s is None else float(now_s)
        base_cap = max(MIN_MAX_PER_ACCOUNT, min(int(max_per_account or DEFAULT_MAX_PER_ACCOUNT), MAX_MAX_PER_ACCOUNT))
        store = hub.s if (hub is not None and hasattr(hub, "s")) else hub
        parked_set = set((handoff.settings(store).get("parked") or [])) if store is not None else set()
        raw_accounts = list(accounts_override) if accounts_override is not None else discovery.accounts()
        use_map = usage_override if usage_override is not None else acct_mod.usage()

        with self._lock:
            self._prune(now_s)
            active = self._active_counts(now_s)
            backoffs = dict(self._backoffs)
            rows = []
            for a in raw_accounts:
                kind = a.get("kind")
                if kind not in (provs or POOL_PROVIDERS) or a["name"] in excl:
                    continue
                if provider_ban.normalize_provider(kind) in banned_set:
                    continue
                rows.append(self._evaluate_account(
                    a, use_map.get(a["name"]),
                    active_slots=active.get(a["name"], 0),
                    backoff=backoffs.get(a["name"]),
                    parked=a["name"] in parked_set,
                    banned=False,
                    base_cap=base_cap,
                    now_s=now_s,
                ))

            granted = []
            for _ in range(want):
                open_accts = [r for r in rows if r["available_slots"] > 0]
                if not open_accts:
                    break
                # Balance active slots while honoring bottleneck headroom:
                # For the 1st slot, pick the highest bottleneck_left_pct; as leases stack on one account,
                # spread across healthy accounts with spare slots proportional to bottleneck_left_pct.
                open_accts.sort(key=lambda r: (
                    0 if r["status"] == "READY" else 1,
                    -(r["bottleneck_left_pct"] / (r["active_slots"] + 1)),
                    -(r["weekly_left_pct"] if r["weekly_left_pct"] is not None else 50),
                    -r["available_slots"],
                    r["active_slots"],
                    r["name"],
                ))
                pick = open_accts[0]
                lid = f"ql-{uuid.uuid4().hex[:10]}"
                rec = {
                    "lease_id": lid,
                    "account": pick["name"],
                    "provider": pick["provider"],
                    "holder": str(holder or "owner")[:80],
                    "created_at": iso_from_epoch(now_s),
                    "expires_at": iso_from_epoch(now_s + ttl),
                    "expires_epoch": now_s + ttl,
                }
                self._leases[lid] = rec
                pick["active_slots"] += 1
                pick["available_slots"] -= 1
                granted.append({
                    **{k: v for k, v in rec.items() if k != "expires_epoch"},
                    "session_used_pct": pick["session_used_pct"],
                    "weekly_used_pct": pick["weekly_used_pct"],
                    "bottleneck_left_pct": pick["bottleneck_left_pct"],
                    "config_dir": pick["config_dir"],
                    "env": self._account_env_hint(pick["name"], pick["provider"]),
                })

        if granted:
            return {
                "ok": True,
                "providers": list(provs or ()),
                "requested": want,
                "granted_count": len(granted),
                "leases": granted,
                "action": "PROCEED" if len(granted) == want else "PARTIAL_LEASE",
                "backoff_seconds": 0 if len(granted) == want else 15,
                "guidance": (
                    f"Granted {len(granted)}/{want} slot(s) across "
                    + ", ".join(sorted({g["account"] for g in granted}))
                    + ". Call `sb quota release <lease_id>` when done (or `sb quota report-429 <acct>` on HTTP 429)."
                ),
            }

        total_cap = sum(r["max_concurrency"] for r in rows)
        if total_cap > 0:
            action, bo_s = "WAIT_SLOTS", 15
            guidance = f"All {total_cap} concurrency slots ({','.join(provs or ())}) are busy; wait {bo_s}s for a release instead of bursting."
        else:
            waits = [r["backoff_seconds"] for r in rows if r["backoff_seconds"] and r["backoff_seconds"] > 0]
            action, bo_s = "PAUSE_AND_CHECKPOINT", (min(waits) if waits else DEFAULT_429_COOLDOWN_S)
            guidance = (
                f"Zero accounts ({','.join(provs or ())}) have safe 5h/weekly headroom. Checkpoint progress now and back off {bo_s}s "
                "before retrying."
            )
        return {
            "ok": False,
            "providers": list(provs or ()),
            "requested": want,
            "granted_count": 0,
            "leases": [],
            "action": action,
            "backoff_seconds": bo_s,
            "guidance": guidance,
        }

    def release(self, lease_id):
        with self._cond:
            row = self._leases.pop(str(lease_id or "").strip(), None)
            if row:
                self._cond.notify_all()
        return {"ok": True, "released": bool(row), "lease_id": lease_id, "account": row["account"] if row else None}

    def report_429(self, hub=None, *, account, lease_id=None, retry_after_s=None, reset_at=None,
                   reason="HTTP 429 RESOURCE_EXHAUSTED", providers=None, now_s=None,
                   usage_override=None, accounts_override=None):
        """Immediately put `account` into 429 backoff cooldown and return next healthy spill account."""
        acct = str(account or "").strip()
        if not acct:
            raise ValueError("account is required")
        now_s = time.time() if now_s is None else float(now_s)
        wait_s = DEFAULT_429_COOLDOWN_S
        if retry_after_s is not None:
            wait_s = max(15, min(int(float(retry_after_s)), MAX_429_COOLDOWN_S))
        if reset_at:
            ep = epoch(reset_at)
            if ep > now_s:
                wait_s = max(wait_s, min(int(math.ceil(ep - now_s)), MAX_429_COOLDOWN_S))

        with self._cond:
            self._prune(now_s)
            if lease_id:
                self._leases.pop(str(lease_id).strip(), None)
                self._cond.notify_all()
            prev = self._backoffs.get(acct)
            hits = (prev["count"] if prev else 0) + 1
            if retry_after_s is None and not reset_at:
                wait_s = min(MAX_429_COOLDOWN_S, DEFAULT_429_COOLDOWN_S * (2 ** min(hits - 1, 3)))
            until = now_s + wait_s
            if prev and prev.get("until_epoch", 0) > until:
                until = prev["until_epoch"]
                wait_s = max(1, int(math.ceil(until - now_s)))
            self._backoffs[acct] = {
                "account": acct,
                "until_epoch": until,
                "until": iso_from_epoch(until),
                "reason": str(reason or "HTTP 429")[:200],
                "reported_at": iso_from_epoch(now_s),
                "count": hits,
            }

        raw_accounts = list(accounts_override) if accounts_override is not None else discovery.accounts()
        provs = parse_providers(providers=providers)
        if not provs:
            prov = next((a["kind"] for a in raw_accounts if a["name"] == acct), None)
            provs = (prov,) if prov else None
        snap = self.snapshot(
            hub, providers=provs, now_s=now_s,
            usage_override=usage_override, accounts_override=accounts_override,
        )
        return {
            "ok": True,
            "account": acct,
            "backoff_seconds": wait_s,
            "backoff_until": iso_from_epoch(until),
            "hits": hits,
            "recommendation": snap["recommendation"],
        }


GOVERNOR = QuotaGovernor()
