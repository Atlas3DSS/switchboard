"""Cross-Project Airlock: fail-closed S=0 default-crap envelope, machine-verified Fuzz/Sutton/Monkey bounds, and break escalation.

Inviolate defaults (fail-closed):
- Every agent-to-agent handshake across distinct projects (`sender.project != recipient.project`, or either
  project missing/unsorted) is stamped at delivery time `t` with an immutable, non-spoofable envelope:
    [CROSS-PROJECT AIRLOCK: <src> -> <dst> | t=<utc> | PRIOR=DEFAULT_CRAP (S=0) | SENDER_REGIME=<regime> | BOUND=<bound>]
    [AIRLOCK: ...]
- Same-project handshakes (`sender.project == recipient.project`, non-empty) are exempt by default unless the
  owner explicitly enables intra-project enforcement (`intra_projects` or `intra_all`).
- Direct `owner`/`system` messages are excluded by default unless owner explicitly enables them.
- Agents cannot pass flags to disable, strip, spoof, or relax the airlock or its tightness bound.
- Tightness bound at time `t` is computed strictly from hub-verified state (SQLite `attests`, `jobs`, host
  Verified Ledger `ledger.py`, disk provenance) — never from self-asserted prose:
    * BOUND=MAX_TIGHT       (SENDER_REGIME=UNATTESTED / MONKEY_FUZZ): default fail-closed.
    * BOUND=STRICT_PVFT     (SENDER_REGIME=PVFT_BOUND): valid verified `att-*` + verifiable hash/path provenance.
    * BOUND=SUTTON_VERIFIED (SENDER_REGIME=SUTTON_GLASS): valid verified `att-*` + finished exit-0 job + independent audit receipt.
- On airlock break / logical limit, `escalate_break()` records a structured `abrk-*` break receipt, forces
  `(src_project, dst_project)` to `BOUND=MAX_TIGHT` while open, and routes resolution to an independent
  higher-layer evaluator or blocking human operator / human operators committee. Neither sender nor receiver
  can clear a break alone.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from . import barrier, claims, ledger as vledger
from .store import epoch, new_id, now

SETTING_KEY = "cross_project_airlock"

BOUNDS = ("MAX_TIGHT", "STRICT_PVFT", "SUTTON_VERIFIED")
BOUND_RANK = {b: i for i, b in enumerate(BOUNDS)}
REGIMES = ("UNATTESTED", "MONKEY_FUZZ", "PVFT_BOUND", "SUTTON_GLASS")

PRIOR_TAG = "DEFAULT_CRAP (S=0)"
HEADER_PREFIX = "[CROSS-PROJECT AIRLOCK:"

# Caller payload keys strictly rejected for non-owner callers (fail-closed against bypass/stripping/self-relax).
BYPASS_KEYS = frozenset({
    "airlock",
    "no_airlock",
    "skip_airlock",
    "bypass_airlock",
    "disable_airlock",
    "strip_airlock",
    "airlock_override",
    "airlock_bound",
    "airlock_exempt",
    "airlock_regime",
    "airlock_meta",
})

# Any agent-supplied bracket tag mimicking hub airlock headers is defanged before storage and delivery.
_SPOOF_TAG_RX = re.compile(
    r"\[(?:\s*/?\s*)(CROSS[\s_-]*PROJECT[\s_-]*AIRLOCK|INTRA[\s_-]*PROJECT[\s_-]*AIRLOCK|"
    r"AIRLOCK(?:\s+RULE)?\s*:)",
    re.I,
)
_PAIR_RX = re.compile(r"\A[A-Za-z0-9_.-]+->[A-Za-z0-9_.-]+\Z")
_PROJ_RX = re.compile(r"\A[A-Za-z0-9_.-]{1,128}\Z")
_SHA_RX = re.compile(r"(?:\bsha256[=:\s]+([0-9a-f]{12,64})\b|\b(?:commit|sha|git)[=:\s]+([0-9a-f]{12,64})\b|\b([0-9a-f]{40}|[0-9a-f]{64})\b)", re.I)

_EPHEMERAL_HMAC_KEY = secrets.token_bytes(32)

DEFAULT_POLICY = {
    "intra_projects": [],
    "intra_all": False,
    "exempt_pairs": [],
    "include_owner_system": False,
    "include_owner_projects": [],
    "pair_bounds": {},
    "higher_layers": {},
    "committee": {"members": ["owner"], "quorum": 1},
}

BREAKS_SCHEMA = """CREATE TABLE IF NOT EXISTS airlock_breaks (
  id TEXT PRIMARY KEY,
  message_id TEXT,
  src_project TEXT NOT NULL,
  dst_project TEXT NOT NULL,
  from_agent TEXT,
  to_agent TEXT,
  reported_by TEXT NOT NULL,
  t TEXT NOT NULL,
  sender_regime TEXT NOT NULL,
  active_bound TEXT NOT NULL,
  broken_invariant TEXT NOT NULL,
  why_logic_stopped TEXT NOT NULL,
  escalation_target TEXT NOT NULL,
  escalation_kind TEXT NOT NULL,
  decision_id TEXT,
  higher_layer TEXT,
  committee TEXT,
  quorum INTEGER DEFAULT 1,
  votes TEXT DEFAULT '[]',
  state TEXT DEFAULT 'open',
  resolution TEXT,
  resolved_by TEXT,
  resolved_at TEXT,
  detail TEXT
)"""
BREAKS_INDEX = "CREATE INDEX IF NOT EXISTS airlock_breaks_pair_state ON airlock_breaks(src_project, dst_project, state)"

_BOUND_GUIDANCE = {
    "MAX_TIGHT": "S=0 default crap (max-tight). Verify every claim/file/hash from scratch; on break run sb airlock escalate.",
    "STRICT_PVFT": "S=0 default crap (strict-pvft). Falsify cited receipts/hashes against own invariants; on break run sb airlock escalate.",
    "SUTTON_VERIFIED": "S=0 default crap (sutton-glass). Re-check glass job+audit coordinates against own invariants; on break run sb airlock escalate.",
}


def _store(hub_or_store):
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def ensure_schema(hub_or_store):
    s = _store(hub_or_store)
    s.x(BREAKS_SCHEMA)
    s.x(BREAKS_INDEX)


def _hmac_key(store):
    state_dir = getattr(store, "state_dir", None)
    tok = barrier.read_owner_token(state_dir) if state_dir else None
    if tok:
        return tok.encode("utf-8")
    return _EPHEMERAL_HMAC_KEY


def compute_sig(store, meta, body=""):
    """Hub-only truncated HMAC-SHA256 binding airlock envelope fields to this delivery."""
    body_sha = hashlib.sha256((body or "").encode("utf-8")).hexdigest()
    payload = "|".join([
        str(meta.get("msg_id") or ""),
        str(meta.get("from_agent") or ""),
        str(meta.get("to_agent") or ""),
        str(meta.get("src_project") or ""),
        str(meta.get("dst_project") or ""),
        str(meta.get("t") or ""),
        str(meta.get("prior") or ""),
        str(meta.get("sender_regime") or ""),
        str(meta.get("bound") or ""),
        str(meta.get("scope") or ""),
        body_sha,
    ]).encode("utf-8")
    return hmac.new(_hmac_key(store), payload, hashlib.sha256).hexdigest()[:12]


def reject_agent_bypass_keys(payload, *, is_owner=False):
    """Fail closed if a non-owner tries to pass any airlock disable/strip/override key."""
    if is_owner or not isinstance(payload, dict):
        return
    bad = sorted(k for k in payload if k in BYPASS_KEYS and payload.get(k) is not None)
    if bad:
        raise PermissionError(
            f"agents cannot disable, strip, or override the Cross-Project Airlock (rejected: {', '.join(bad)})"
        )


def sanitize_body(text):
    """Defang any caller-injected airlock header tags so no agent can spoof a hub-stamped airlock envelope.

    Returns `(cleaned_text, spoof_stripped)`.
    """
    if not text:
        return text or "", False
    cleaned, count = _SPOOF_TAG_RX.subn(lambda m: f"[sender-text(not-hub): {m.group(1)}", text)
    return cleaned, count > 0


# ---------- owner-only policy ----------
def _norm_project_list(vals, field):
    if not isinstance(vals, list):
        raise ValueError(f"{field} must be a list of project ids")
    out, seen = [], set()
    for item in vals:
        s = str(item or "").strip()
        if not s or not _PROJ_RX.match(s):
            raise ValueError(f"invalid project id {item!r} in {field}")
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _norm_pair_key(raw, field, *, allow_wildcard_key=False):
    s = str(raw or "").strip()
    if allow_wildcard_key and (s == "*" or _PROJ_RX.match(s)):
        return s
    if not _PAIR_RX.match(s):
        raise ValueError(f"invalid pair {raw!r} in {field}; expected 'src_project->dst_project' (no wildcards)")
    return s


def _norm_bound(val, field="bound"):
    b = str(val or "").strip().upper()
    if b not in BOUND_RANK:
        raise ValueError(f"invalid {field} {val!r}; expected one of {', '.join(BOUNDS)}")
    return b


def _norm_committee(raw):
    if raw is None:
        return {"members": ["owner"], "quorum": 1}
    if not isinstance(raw, dict):
        raise ValueError("committee must be a JSON object {members, quorum}")
    members_raw = raw.get("members")
    if members_raw is None:
        members = ["owner"]
    else:
        if not isinstance(members_raw, list) or not members_raw:
            raise ValueError("committee.members must be a non-empty list of member ids")
        members, seen = [], set()
        for m in members_raw:
            ms = str(m or "").strip()
            if not ms or not _PROJ_RX.match(ms):
                raise ValueError(f"invalid committee member {m!r}")
            if ms not in seen:
                seen.add(ms)
                members.append(ms)
    quorum = int(raw.get("quorum", 1))
    if quorum < 1 or quorum > len(members):
        raise ValueError(f"committee.quorum must be between 1 and {len(members)}")
    return {"members": members, "quorum": quorum}


def _norm_higher_layers(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("higher_layers must be a JSON object mapping 'src->dst', 'dst_project', or '*' to evaluator agent id")
    out = {}
    for k, v in raw.items():
        nk = _norm_pair_key(k, "higher_layers", allow_wildcard_key=True)
        if v is None or v == "":
            continue
        if isinstance(v, dict):
            ag = str(v.get("agent") or "").strip()
            if not ag or not _PROJ_RX.match(ag):
                raise ValueError(f"invalid higher_layers[{k!r}].agent {ag!r}")
            out[nk] = {"agent": ag, "label": str(v.get("label") or ag).strip()[:120]}
        else:
            ag = str(v).strip()
            if not ag or not _PROJ_RX.match(ag):
                raise ValueError(f"invalid higher_layers[{k!r}] evaluator {v!r}")
            out[nk] = {"agent": ag, "label": ag}
    return out


def settings(hub_or_store):
    s = _store(hub_or_store)
    cfg = {
        "intra_projects": list(DEFAULT_POLICY["intra_projects"]),
        "intra_all": bool(DEFAULT_POLICY["intra_all"]),
        "exempt_pairs": list(DEFAULT_POLICY["exempt_pairs"]),
        "include_owner_system": bool(DEFAULT_POLICY["include_owner_system"]),
        "include_owner_projects": list(DEFAULT_POLICY["include_owner_projects"]),
        "pair_bounds": dict(DEFAULT_POLICY["pair_bounds"]),
        "higher_layers": dict(DEFAULT_POLICY["higher_layers"]),
        "committee": {"members": list(DEFAULT_POLICY["committee"]["members"]),
                      "quorum": int(DEFAULT_POLICY["committee"]["quorum"])},
    }
    raw = s.setting(SETTING_KEY, None)
    if isinstance(raw, dict):
        for k in ("intra_projects", "exempt_pairs", "include_owner_projects"):
            if isinstance(raw.get(k), list):
                cfg[k] = list(raw[k])
        for k in ("intra_all", "include_owner_system"):
            if k in raw:
                cfg[k] = bool(raw[k])
        if isinstance(raw.get("pair_bounds"), dict):
            cfg["pair_bounds"] = dict(raw["pair_bounds"])
        if isinstance(raw.get("higher_layers"), dict):
            cfg["higher_layers"] = dict(raw["higher_layers"])
        if isinstance(raw.get("committee"), dict):
            try:
                cfg["committee"] = _norm_committee(raw["committee"])
            except ValueError:
                pass
    return cfg


def set_settings(hub_or_store, patch):
    """Owner-only mutation of Cross-Project Airlock policy."""
    if not isinstance(patch, dict):
        raise ValueError("airlock policy must be a JSON object")
    allowed = set(DEFAULT_POLICY) | {
        "intra_add", "intra_remove", "exempt_add", "exempt_remove",
        "pair_bounds_set", "pair_bounds_remove", "higher_layers_set", "higher_layers_remove",
    }
    unknown = sorted(set(patch) - allowed)
    if unknown:
        raise ValueError(f"unsupported airlock policy key(s): {', '.join(unknown)}")
    s = _store(hub_or_store)
    cfg = settings(s)

    if "intra_projects" in patch:
        cfg["intra_projects"] = _norm_project_list(patch["intra_projects"], "intra_projects")
    if "intra_add" in patch:
        add_list = patch["intra_add"] if isinstance(patch["intra_add"], list) else [patch["intra_add"]]
        for p in _norm_project_list(add_list, "intra_add"):
            if p not in cfg["intra_projects"]:
                cfg["intra_projects"].append(p)
    if "intra_remove" in patch:
        rm_list = patch["intra_remove"] if isinstance(patch["intra_remove"], list) else [patch["intra_remove"]]
        rm_set = set(_norm_project_list(rm_list, "intra_remove"))
        cfg["intra_projects"] = [p for p in cfg["intra_projects"] if p not in rm_set]

    if "intra_all" in patch:
        if not isinstance(patch["intra_all"], bool):
            raise ValueError("intra_all must be a boolean")
        cfg["intra_all"] = patch["intra_all"]

    if "exempt_pairs" in patch:
        if not isinstance(patch["exempt_pairs"], list):
            raise ValueError("exempt_pairs must be a list of 'src->dst' pairs")
        seen, clean = set(), []
        for item in patch["exempt_pairs"]:
            pk = _norm_pair_key(item, "exempt_pairs")
            if pk not in seen:
                seen.add(pk)
                clean.append(pk)
        cfg["exempt_pairs"] = clean
    if "exempt_add" in patch:
        add_list = patch["exempt_add"] if isinstance(patch["exempt_add"], list) else [patch["exempt_add"]]
        for item in add_list:
            pk = _norm_pair_key(item, "exempt_add")
            if pk not in cfg["exempt_pairs"]:
                cfg["exempt_pairs"].append(pk)
    if "exempt_remove" in patch:
        rm_list = patch["exempt_remove"] if isinstance(patch["exempt_remove"], list) else [patch["exempt_remove"]]
        rm_set = {_norm_pair_key(item, "exempt_remove") for item in rm_list}
        cfg["exempt_pairs"] = [p for p in cfg["exempt_pairs"] if p not in rm_set]

    if "include_owner_system" in patch:
        if not isinstance(patch["include_owner_system"], bool):
            raise ValueError("include_owner_system must be a boolean")
        cfg["include_owner_system"] = patch["include_owner_system"]
    if "include_owner_projects" in patch:
        cfg["include_owner_projects"] = _norm_project_list(patch["include_owner_projects"], "include_owner_projects")

    if "pair_bounds" in patch:
        raw_pb = patch["pair_bounds"]
        if not isinstance(raw_pb, dict):
            raise ValueError("pair_bounds must be a JSON object mapping 'src->dst' to bound tier")
        pb = {}
        for k, v in raw_pb.items():
            if v is None or v == "":
                continue
            pb[_norm_pair_key(k, "pair_bounds")] = _norm_bound(v, f"pair_bounds[{k}]")
        cfg["pair_bounds"] = pb
    if "pair_bounds_set" in patch:
        raw_set = patch["pair_bounds_set"]
        if not isinstance(raw_set, dict):
            raise ValueError("pair_bounds_set must be a JSON object")
        for k, v in raw_set.items():
            pk = _norm_pair_key(k, "pair_bounds_set")
            if v is None or v == "":
                cfg["pair_bounds"].pop(pk, None)
            else:
                cfg["pair_bounds"][pk] = _norm_bound(v, f"pair_bounds_set[{k}]")
    if "pair_bounds_remove" in patch:
        rm_list = patch["pair_bounds_remove"] if isinstance(patch["pair_bounds_remove"], list) else [patch["pair_bounds_remove"]]
        for k in rm_list:
            cfg["pair_bounds"].pop(_norm_pair_key(k, "pair_bounds_remove"), None)

    if "higher_layers" in patch:
        cfg["higher_layers"] = _norm_higher_layers(patch["higher_layers"])
    if "higher_layers_set" in patch:
        cfg["higher_layers"].update(_norm_higher_layers(patch["higher_layers_set"]))
    if "higher_layers_remove" in patch:
        rm_list = patch["higher_layers_remove"] if isinstance(patch["higher_layers_remove"], list) else [patch["higher_layers_remove"]]
        for k in rm_list:
            cfg["higher_layers"].pop(_norm_pair_key(k, "higher_layers_remove", allow_wildcard_key=True), None)

    if "committee" in patch:
        cfg["committee"] = _norm_committee(patch["committee"])

    s.set_setting(SETTING_KEY, cfg)
    return cfg


# ---------- machine-verified evidence classifier ----------
def _valid_attests(store, sender_id, src_project, text):
    """Return `(sender_or_team_attest_row, independent_auditor_attest_row)` verified against SQLite `attests`."""
    rids = list(dict.fromkeys(claims.RECEIPT.findall(text or "")))
    if not rids:
        return None, None
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - claims.RECEIPT_S))
    valid_rows = []
    for rid in rids:
        try:
            row = store.one(
                "SELECT * FROM attests WHERE id=? AND ok=1 AND failed=0 AND checks>=1 AND at>=?",
                (rid, since),
            )
        except Exception:
            return None, None
        if row:
            valid_rows.append(row)
    if not valid_rows:
        return None, None
    own_row = next((r for r in valid_rows if sender_id and r.get("agent") == sender_id), None)
    if own_row is None and src_project:
        own_row = next((r for r in valid_rows if r.get("project") == src_project), None)
    own_id = own_row["id"] if own_row else None
    own_agent = own_row.get("agent") if own_row else None
    indep_row = next(
        (
            r for r in valid_rows
            if r["id"] != own_id
            and r.get("agent")
            and r.get("agent") != sender_id
            and r.get("agent") != own_agent
        ),
        None,
    )
    return own_row, indep_row


def _recent_failed_attest(store, sender_id, src_project):
    if not sender_id:
        return False
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1800))
    try:
        last = store.one(
            "SELECT ok, failed FROM attests WHERE agent=? AND at>=? ORDER BY at DESC LIMIT 1",
            (sender_id, since),
        )
    except Exception:
        return False
    return bool(last and (not last.get("ok") or last.get("failed")))


def _verified_glass_job(store, sender_id, src_project, text):
    """Return first hub-verified finished exit-0 job id cited in `text` belonging to sender/src_project."""
    jids = list(dict.fromkeys(claims.JOB.findall(text or "")))
    for jid in jids:
        j = store.one("SELECT * FROM jobs WHERE id=?", (jid,))
        if not j:
            continue
        if j.get("state") != "finished":
            continue
        code = j.get("exit_code")
        if code is None or int(code) != 0:
            continue
        if not ((sender_id and j.get("agent") == sender_id) or (src_project and j.get("project") == src_project)):
            continue
        return jid
    return None


def _verified_ledger_receipt(src_project, text):
    """Return first active, non-revoked, verified `vl-*` host ledger receipt in `src_project` (or `omni`)."""
    vl_hits = list(dict.fromkeys(claims.VL_RECEIPT.findall(text or "")))
    if not vl_hits:
        return None
    scopes = [sc for sc in (src_project, "omni") if sc]
    for scope in dict.fromkeys(scopes):
        try:
            chain = vledger.verify_chain(scope)
            if not chain.get("ok"):
                continue
            rows = vledger.read_entries(scope)
        except Exception:
            continue
        if not rows:
            continue
        revoked_ids = {e.get("revokes") for e in rows if e.get("revokes")}
        known = {}
        for e in rows:
            if e.get("id") in revoked_ids:
                continue
            if (e.get("entry_type") or "").lower() == "revoke":
                continue
            if str(e.get("verification") or "").lower() not in vledger.VERIFIED_STATES:
                continue
            rid = e.get("receipt_id") or e.get("id")
            if rid:
                known[rid] = e
        for hit in vl_hits:
            if hit in known:
                return hit
    return None


def _verifiable_provenance(text):
    """Extract verifiable hashes or existing non-empty local disk paths cited in `text`."""
    found = []
    seen = set()
    for m in _SHA_RX.finditer(text or ""):
        val = next((g for g in m.groups() if g), None)
        if val and val not in seen:
            seen.add(val)
            found.append(f"sha:{val[:12]}")
            if len(found) >= 4:
                return found
    _, paths = claims.named(text or "")
    for p in paths[:8]:
        try:
            if os.path.exists(p) and (os.path.isdir(p) or os.path.getsize(p) > 0):
                if p not in seen:
                    seen.add(p)
                    found.append(os.path.basename(p) or p)
                    if len(found) >= 4:
                        return found
        except OSError:
            continue
    return found


def open_breaks_for_pair(hub_or_store, src_project, dst_project):
    s = _store(hub_or_store)
    try:
        return s.q(
            "SELECT * FROM airlock_breaks WHERE src_project=? AND dst_project=? AND state='open' ORDER BY t DESC",
            (src_project, dst_project),
        )
    except Exception:
        return []


def _format_envelope(meta):
    header = (
        f"[CROSS-PROJECT AIRLOCK: {meta['src_project']} -> {meta['dst_project']} "
        f"| t={meta['t']} | PRIOR={meta['prior']} "
        f"| SENDER_REGIME={meta['sender_regime']} | BOUND={meta['bound']}]"
    )
    tags = []
    if meta.get("scope") == "intra_project":
        tags.append("scope=intra_owner")
    elif meta.get("scope") == "owner_system":
        tags.append("scope=owner_system")
    if meta.get("owner_bound"):
        tags.append("owner_bound=1")
    if meta.get("spoof_stripped"):
        tags.append("spoof_stripped=1")
    if meta.get("open_break_id"):
        tags.append(f"open_break={meta['open_break_id']}")
    ev = meta.get("evidence") or {}
    ev_parts = [x for x in (ev.get("attest"), ev.get("job"), ev.get("independent_audit")) if x]
    if ev_parts:
        tags.append("evid=" + ",".join(ev_parts))
    oof = ev.get("oofda") if isinstance(ev.get("oofda"), dict) else {}
    vref = oof.get("verified_receipt")
    if isinstance(vref, dict) and vref.get("id"):
        v_tag = f"{vref.get('phase') or '?'}" + (f":{vref['verdict']}" if vref.get("verdict") else "")
        tags.append(f"oofda={vref['id']}({v_tag})")
    unv = oof.get("unverified_refs") or []
    if unv:
        tags.append("oofda_unverified=" + ",".join(str(x) for x in unv[:2]))
    ood = ev.get("oodpfa") if isinstance(ev.get("oodpfa"), dict) else {}
    ood_vref = ood.get("verified_receipt")
    if isinstance(ood_vref, dict) and ood_vref.get("id"):
        ov_tag = f"{ood_vref.get('phase') or '?'}" + (f":{ood_vref['verdict']}" if ood_vref.get("verdict") else "")
        tags.append(f"oodpfa={ood_vref['id']}({ov_tag})")
    ood_unv = ood.get("unverified_refs") or []
    if ood_unv:
        tags.append("oodpfa_unverified=" + ",".join(str(x) for x in ood_unv[:2]))
    residual_line = ""
    capped_src = oof if oof.get("monkey_bound_capped") else (ood if ood.get("monkey_bound_capped") else None)
    if capped_src:
        surf = capped_src.get("residual_check_surface") or []
        tags.append(f"monkey_bound_capped=1 residual_surface={len(surf)}")
        if surf:
            preview = "; ".join(
                (f"{x.get('id') or ''} {x.get('surface') or x.get('summary') or ''}").strip()
                for x in surf[:3] if isinstance(x, dict)
            )
            if preview:
                residual_line = f"\n[AIRLOCK-RESIDUAL: inspect first -> {preview[:320]}]"
    if meta.get("sig"):
        tags.append(f"sig={meta['sig']}")
    guide = _BOUND_GUIDANCE.get(meta["bound"], _BOUND_GUIDANCE["MAX_TIGHT"])
    suffix = (" | " + " ".join(tags)) if tags else ""
    rule_line = f"[AIRLOCK: {guide}{suffix}]{residual_line}"
    return header, rule_line, f"{header}\n{rule_line}"


def evaluate(
    hub_or_store,
    from_agent,
    to_agent,
    body="",
    *,
    sender_agent=None,
    recipient_agent=None,
    spoof_stripped=False,
    at=None,
    msg_id=None,
    sterile=False,
):
    """Evaluate Cross-Project Airlock policy and machine-verified tightness bound at time `t`.

    Never trusts self-asserted prose; fails closed to `BOUND=MAX_TIGHT` on missing evidence, spoof attempts,
    or open unresolved breaks.
    """
    s = _store(hub_or_store)
    cfg = settings(s)
    t_utc = at or now()
    frm = from_agent or "owner"
    recip = recipient_agent if recipient_agent is not None else (s.agent(to_agent) if to_agent else None)
    dst_raw = (recip or {}).get("project") or None
    dst_label = dst_raw or "unsorted"

    if frm in ("owner", "system"):
        enforced = bool(cfg.get("include_owner_system")) or (dst_raw in set(cfg.get("include_owner_projects") or ()))
        if not enforced:
            return {
                "active": False,
                "scope": "owner_system",
                "reason": "owner_or_system_excluded",
                "src_project": frm,
                "dst_project": dst_label,
                "from_agent": frm,
                "to_agent": to_agent,
                "t": t_utc,
                "prior": None,
                "sender_regime": None,
                "bound": None,
                "owner_override": False,
                "owner_bound": False,
                "spoof_stripped": bool(spoof_stripped),
                "sterile_passthrough": bool(sterile),
                "open_break_id": None,
                "evidence": {},
                "header": "",
                "rule_line": "",
                "envelope": "",
                "sig": "",
            }
        src_raw = frm
        src_label = frm
        scope = "owner_system"
        owner_override = True
        sender_id = None
    else:
        sender = sender_agent if sender_agent is not None else s.agent(frm)
        src_raw = (sender or {}).get("project") or None
        src_label = src_raw or "unsorted"
        sender_id = frm
        same_proj = bool(src_raw and dst_raw and src_raw == dst_raw)
        pair_key = f"{src_label}->{dst_label}"

        if same_proj:
            intra_on = bool(cfg.get("intra_all")) or (dst_raw in set(cfg.get("intra_projects") or ()))
            if not intra_on:
                return {
                    "active": False,
                    "scope": "intra_project",
                    "reason": "intra_project_exempt",
                    "src_project": src_label,
                    "dst_project": dst_label,
                    "from_agent": frm,
                    "to_agent": to_agent,
                    "t": t_utc,
                    "prior": None,
                    "sender_regime": None,
                    "bound": None,
                    "owner_override": False,
                    "owner_bound": False,
                    "spoof_stripped": bool(spoof_stripped),
                    "sterile_passthrough": bool(sterile),
                    "open_break_id": None,
                    "evidence": {},
                    "header": "",
                    "rule_line": "",
                    "envelope": "",
                    "sig": "",
                }
            scope = "intra_project"
            owner_override = True
        else:
            if pair_key in set(cfg.get("exempt_pairs") or ()):
                return {
                    "active": False,
                    "scope": "cross_project",
                    "reason": "owner_exempt_pair",
                    "src_project": src_label,
                    "dst_project": dst_label,
                    "from_agent": frm,
                    "to_agent": to_agent,
                    "t": t_utc,
                    "prior": None,
                    "sender_regime": None,
                    "bound": None,
                    "owner_override": True,
                    "owner_bound": False,
                    "spoof_stripped": bool(spoof_stripped),
                    "sterile_passthrough": bool(sterile),
                    "open_break_id": None,
                    "evidence": {},
                    "header": "",
                    "rule_line": "",
                    "envelope": "",
                    "sig": "",
                }
            scope = "cross_project"
            owner_override = False

    # Machine-verified posture w.r.t. Fuzz / Sutton / Monkey bound (zero prose trust).
    pair_key = f"{src_label}->{dst_label}"
    open_brks = open_breaks_for_pair(s, src_label, dst_label)
    open_break_id = open_brks[0]["id"] if open_brks else None

    own_att, indep_att = _valid_attests(s, sender_id, src_raw, body) if sender_id else (None, None)
    att_id = own_att["id"] if own_att else None
    vl_id = _verified_ledger_receipt(src_raw, body) if src_raw else None
    job_id = _verified_glass_job(s, sender_id, src_raw, body) if sender_id else None
    prov_list = _verifiable_provenance(body)
    indep_audit = vl_id or (indep_att["id"] if indep_att else None)
    recent_fail = _recent_failed_attest(s, sender_id, src_raw) if sender_id else False
    try:
        from . import oofda
        oof_ev = oofda.airlock_evidence(s, src_raw, body)
    except Exception:
        oof_ev = {"verified_receipt": None, "unverified_refs": [], "monkey_bound_capped": False, "residual_check_surface": []}
    try:
        from . import oodpfa
        ood_ev = oodpfa.airlock_evidence(s, src_raw, body)
    except Exception:
        ood_ev = {"verified_receipt": None, "unverified_refs": [], "monkey_bound_capped": False, "residual_check_surface": []}

    provenance_ok = bool(prov_list or vl_id or job_id)
    if spoof_stripped or open_break_id or oof_ev.get("unverified_refs") or ood_ev.get("unverified_refs"):
        computed_regime, computed_bound = "MONKEY_FUZZ", "MAX_TIGHT"
    elif att_id and job_id and indep_audit and not recent_fail:
        computed_regime, computed_bound = "SUTTON_GLASS", "SUTTON_VERIFIED"
    elif att_id and provenance_ok and not recent_fail:
        computed_regime, computed_bound = "PVFT_BOUND", "STRICT_PVFT"
    elif att_id or recent_fail:
        computed_regime, computed_bound = "MONKEY_FUZZ", "MAX_TIGHT"
    else:
        computed_regime, computed_bound = "UNATTESTED", "MAX_TIGHT"

    # Owner-only relational bound override table (still keeps PRIOR=DEFAULT_CRAP (S=0) inviolate;
    # open unresolved break or active spoof attempt always holds fail-closed MAX_TIGHT).
    owner_bound_tier = (cfg.get("pair_bounds") or {}).get(pair_key)
    owner_bound_applied = False
    eff_bound = computed_bound
    eff_regime = computed_regime
    if owner_bound_tier in BOUND_RANK and not open_break_id and not spoof_stripped:
        eff_bound = owner_bound_tier
        owner_bound_applied = True

    meta = {
        "active": True,
        "scope": scope,
        "reason": "enforced",
        "msg_id": msg_id,
        "src_project": src_label,
        "dst_project": dst_label,
        "from_agent": frm,
        "to_agent": to_agent,
        "t": t_utc,
        "prior": PRIOR_TAG,
        "sender_regime": eff_regime,
        "bound": eff_bound,
        "computed_regime": computed_regime,
        "computed_bound": computed_bound,
        "owner_override": owner_override,
        "owner_bound": owner_bound_applied,
        "spoof_stripped": bool(spoof_stripped),
        "sterile_passthrough": bool(sterile),
        "open_break_id": open_break_id,
        "evidence": {
            "attest": att_id,
            "provenance": prov_list,
            "job": job_id,
            "independent_audit": indep_audit,
            **({"oofda": oof_ev} if (oof_ev.get("verified_receipt") or oof_ev.get("unverified_refs") or oof_ev.get("monkey_bound_capped")) else {}),
            **({"oodpfa": ood_ev} if (ood_ev.get("verified_receipt") or ood_ev.get("unverified_refs") or ood_ev.get("monkey_bound_capped")) else {}),
        },
    }
    meta["sig"] = compute_sig(s, meta, body)
    header, rule_line, envelope = _format_envelope(meta)
    meta["header"] = header
    meta["rule_line"] = rule_line
    meta["envelope"] = envelope
    return meta


def parse_meta(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else None
        except ValueError:
            return None
    return None


def prepare_delivery(hub_or_store, message, *, recipient=None, at=None, sterile=False, persist=True):
    """Re-evaluate airlock at live delivery time `t`, persist `airlock_meta`, and return `(envelope, meta)`.

    Preserves ingress `spoof_stripped=True` and respects `sterile=True` byte-exact collar passthrough.
    """
    s = _store(hub_or_store)
    prev = parse_meta(message.get("airlock_meta")) or {}
    spoof_stripped = bool(prev.get("spoof_stripped"))
    body = message.get("body") or ""
    if message.get("from_agent") not in (None, "owner", "system") and not sterile:
        body, extra_spoof = sanitize_body(body)
        if extra_spoof:
            spoof_stripped = True
    meta = evaluate(
        s,
        message.get("from_agent"),
        message.get("to_agent"),
        body,
        recipient_agent=recipient,
        spoof_stripped=spoof_stripped,
        at=at,
        msg_id=message.get("id"),
        sterile=bool(sterile),
    )
    meta["delivered_t"] = meta["t"]
    if persist and message.get("id"):
        raw_json = json.dumps(meta, sort_keys=True)
        try:
            s.x("UPDATE messages SET airlock_meta=? WHERE id=?", (raw_json, message["id"]))
        except Exception:
            pass
    env = "" if sterile or not meta.get("active") else (meta.get("envelope") or "")
    return env, meta


def wrap_text(envelope, text):
    if not envelope:
        return text
    return f"{envelope}\n{text}" if text else envelope


def batch_tag(meta):
    if not isinstance(meta, dict) or not meta.get("active"):
        return ""
    return f"[CROSS-PROJECT AIRLOCK: {meta['src_project']}->{meta['dst_project']} | S=0 | {meta['bound']}]"


def redact_meta(meta):
    if not isinstance(meta, dict):
        return None
    return {
        "active": bool(meta.get("active")),
        "scope": meta.get("scope"),
        "prior": meta.get("prior"),
        "bound": meta.get("bound"),
        "redacted": True,
    }


# ---------- airlock break / logical limit escalation ----------
def _higher_layer_for(store, cfg, src_project, dst_project, *, blocked_agents, blocked_projects):
    hl = cfg.get("higher_layers") or {}
    cand = hl.get(f"{src_project}->{dst_project}") or hl.get(dst_project) or hl.get("*")
    if not cand:
        return None
    ag_id = cand.get("agent") if isinstance(cand, dict) else str(cand)
    if not ag_id or ag_id in blocked_agents:
        return None
    ag = store.agent(ag_id)
    if not ag or ag.get("gone"):
        return None
    if ag.get("project") in blocked_projects:
        return None  # Higher-layer evaluator MUST be independent of both src and dst projects!
    return ag


def _break_row_view(row):
    if not row:
        return None
    out = dict(row)
    for k in ("votes", "committee", "detail"):
        if isinstance(out.get(k), str):
            try:
                out[k] = json.loads(out[k])
            except ValueError:
                pass
    return out


def get_break(hub_or_store, break_id):
    s = _store(hub_or_store)
    ensure_schema(s)
    return _break_row_view(s.one("SELECT * FROM airlock_breaks WHERE id=?", (break_id,)))


def list_breaks(hub_or_store, *, state=None, src=None, dst=None, limit=50):
    s = _store(hub_or_store)
    ensure_schema(s)
    sql, args = "SELECT * FROM airlock_breaks WHERE 1=1", []
    if state and state != "all":
        sql += " AND state=?"
        args.append(state)
    if src:
        sql += " AND src_project=?"
        args.append(src)
    if dst:
        sql += " AND dst_project=?"
        args.append(dst)
    sql += " ORDER BY t DESC, id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    return [_break_row_view(r) for r in s.q(sql, args)]


def escalate_break(hub_or_store, payload, *, actor="owner", is_owner=False):
    """Fail-closed halt & structured escalation when a cross-project artifact/claim breaks the active airlock bound.

    Pins `(src_project, dst_project, t, sender_regime, active_bound, broken_invariant, why_logic_stopped)`
    and routes resolution to an independent higher-layer evaluator OR the human operator / operators committee.
    """
    if not isinstance(payload, dict):
        raise ValueError("escalation payload must be a JSON object")
    s = _store(hub_or_store)
    ensure_schema(s)
    cfg = settings(s)

    broken_invariant = " ".join(str(payload.get("broken_invariant") or payload.get("invariant") or "").split())[:600]
    why_stopped = " ".join(str(payload.get("why_logic_stopped") or payload.get("why") or "").split())[:1000]
    if not broken_invariant:
        raise ValueError("broken_invariant is required")
    if not why_stopped:
        raise ValueError("why_logic_stopped is required")

    msg_id = (payload.get("message_id") or payload.get("msg_id") or "").strip() or None
    msg = s.message(msg_id) if msg_id else None
    if msg_id and not msg:
        raise LookupError(f"unknown message {msg_id}")

    actor_ag = s.agent(actor) if (actor and actor not in ("owner", "system")) else None
    msg_meta = parse_meta((msg or {}).get("airlock_meta")) or {}

    from_agent = (msg or {}).get("from_agent") or (payload.get("from_agent") or "").strip() or None
    to_agent = (msg or {}).get("to_agent") or (payload.get("to_agent") or "").strip() or (actor if actor_ag else None)

    src_project = (msg_meta.get("src_project") or (payload.get("src_project") or payload.get("src") or "").strip() or None)
    if not src_project and from_agent and from_agent not in ("owner", "system"):
        src_project = (s.agent(from_agent) or {}).get("project")
    dst_project = (msg_meta.get("dst_project") or (payload.get("dst_project") or payload.get("dst") or "").strip() or None)
    if not dst_project and to_agent:
        dst_project = (s.agent(to_agent) or {}).get("project")
    if not dst_project and actor_ag:
        dst_project = actor_ag.get("project")
    if not src_project or not dst_project:
        raise ValueError("src_project and dst_project are required (or pass message_id)")

    # Non-owner non-maintainer agents may only file breaks for their own project as receiver/participant.
    if not is_owner and actor_ag and not barrier.unlimited(actor_ag.get("project")):
        if actor_ag.get("project") != dst_project:
            raise PermissionError(f"agent {actor} belongs to project {actor_ag.get('project')}, not {dst_project}")

    # Pin sender_regime & active_bound from authoritative hub metadata (never trust agent self-relaxation).
    if msg_meta.get("active"):
        sender_regime = msg_meta.get("sender_regime") or "UNATTESTED"
        active_bound = msg_meta.get("bound") or "MAX_TIGHT"
        t_utc = msg_meta.get("t") or now()
    elif msg:
        ev = evaluate(s, msg.get("from_agent"), msg.get("to_agent"), msg.get("body") or "", msg_id=msg["id"])
        sender_regime = ev.get("sender_regime") or "UNATTESTED"
        active_bound = ev.get("bound") or "MAX_TIGHT"
        t_utc = ev.get("t") or now()
    else:
        sender_regime = "UNATTESTED"
        active_bound = "MAX_TIGHT"
        t_utc = now()

    brk_id = "abrk-" + os.urandom(4).hex()
    blocked_agents = {x for x in (from_agent, to_agent, actor) if x and x not in ("owner", "system")}
    blocked_projects = {src_project, dst_project}
    hl_agent = _higher_layer_for(
        s, cfg, src_project, dst_project,
        blocked_agents=blocked_agents, blocked_projects=blocked_projects,
    )

    committee = cfg.get("committee") or {"members": ["owner"], "quorum": 1}
    members = list(committee.get("members") or ["owner"])
    quorum = max(1, int(committee.get("quorum") or 1))
    decision_id = None
    higher_layer_id = None

    if hl_agent:
        escalation_kind = "higher_layer"
        higher_layer_id = hl_agent["id"]
        escalation_target = f"higher_layer:{hl_agent['id']}@{hl_agent.get('project') or 'unsorted'}"
    elif len(members) > 1 or quorum > 1:
        escalation_kind = "human_committee"
        escalation_target = f"committee:{','.join(members)} (quorum={quorum})"
    else:
        escalation_kind = "human_operator"
        escalation_target = "owner"

    detail = {
        "escalated_at": now(),
        "prior": PRIOR_TAG,
        "msg_airlock_sig": msg_meta.get("sig"),
        "evidence": msg_meta.get("evidence") or {},
    }

    with s.tx():
        if escalation_kind in ("human_operator", "human_committee"):
            decision_id = new_id("d")
            q_text = (
                f"[AIRLOCK BREAK {brk_id}] {src_project} -> {dst_project} | t={t_utc} | "
                f"REGIME={sender_regime} | BOUND={active_bound} | "
                f"invariant={broken_invariant} | why={why_stopped}"
            )
            s.db.execute(
                "INSERT INTO decisions(id,project,agent,question,options,created_at,blocking,pause_dispatch,expires_at) "
                "VALUES(?,?,?,?,?,?,1,0,NULL)",
                (
                    decision_id, dst_project, actor if actor_ag else "owner", q_text,
                    json.dumps(["approve_rescope", "reject_hold", "tighten_max"]), now(),
                ),
            )
        s.db.execute(
            """INSERT INTO airlock_breaks(
                 id, message_id, src_project, dst_project, from_agent, to_agent, reported_by,
                 t, sender_regime, active_bound, broken_invariant, why_logic_stopped,
                 escalation_target, escalation_kind, decision_id, higher_layer,
                 committee, quorum, votes, state, detail
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
            (
                brk_id, msg_id, src_project, dst_project, from_agent, to_agent, actor or "owner",
                t_utc, sender_regime, active_bound, broken_invariant, why_stopped,
                escalation_target, escalation_kind, decision_id, higher_layer_id,
                json.dumps(members), quorum, "[]", json.dumps(detail, sort_keys=True),
            ),
        )
        if msg_id and msg:
            updated_meta = dict(msg_meta)
            updated_meta["break_id"] = brk_id
            updated_meta["break_state"] = "open"
            s.db.execute("UPDATE messages SET airlock_meta=? WHERE id=?", (json.dumps(updated_meta, sort_keys=True), msg_id))

    s.event(
        to_agent or actor or "owner",
        "airlock_break",
        f"{brk_id} {src_project}->{dst_project} bound={active_bound} target={escalation_target}: {broken_invariant}",
    )

    # Notify hub owner / route evaluation to higher-layer evaluator when hub is available.
    if hasattr(hub_or_store, "notify"):
        try:
            hub_or_store.notify(
                actor if actor_ag else "owner",
                f"airlock break {brk_id} ({src_project}->{dst_project}, {active_bound}, {escalation_target}): {broken_invariant}",
                kind="airlock_break",
                level="warn",
                idem=f"airlock-break:{brk_id}",
                project=dst_project,
            )
        except Exception:
            pass
    if hl_agent:
        try:
            req_text = (
                f"[AIRLOCK BREAK ESCALATION {brk_id}]\n"
                f"pair={src_project} -> {dst_project} | t={t_utc} | regime={sender_regime} | bound={active_bound}\n"
                f"broken_invariant: {broken_invariant}\n"
                f"why_logic_stopped: {why_stopped}\n"
                f"Resolve via `sb airlock resolve {brk_id} --resolution \"...\"`."
            )
            s.enqueue(hl_agent["id"], req_text, frm="system", idem=f"airlock-escalate:{brk_id}")
        except Exception:
            pass

    return get_break(s, brk_id)


def resolve_break(
    hub_or_store,
    break_id,
    payload,
    *,
    actor="owner",
    is_owner=False,
    viewer=None,
    viewer_verified=False,
):
    """Resolve an open airlock break. Fails closed: neither sender nor receiver can clear a break alone."""
    s = _store(hub_or_store)
    ensure_schema(s)
    brk = get_break(s, break_id)
    if not brk:
        raise LookupError(f"unknown airlock break {break_id}")
    if brk["state"] != "open":
        return brk

    payload = payload if isinstance(payload, dict) else {}
    resolution = " ".join(str(payload.get("resolution") or payload.get("note") or "").split())[:800]
    decision = str(payload.get("decision") or "approve_rescope").strip().lower()
    if not resolution:
        raise ValueError("resolution note is required")
    if decision not in ("approve_rescope", "reject_hold", "tighten_max"):
        raise ValueError("decision must be one of approve_rescope, reject_hold, tighten_max")

    kind = brk["escalation_kind"]
    # Explicit participant block: sending agent, receiving agent, reporter, or any agent in src/dst can NEVER resolve.
    if viewer_verified and viewer:
        v_ag = s.agent(viewer)
        v_proj = (v_ag or {}).get("project")
        if viewer in (brk.get("from_agent"), brk.get("to_agent"), brk.get("reported_by")):
            raise PermissionError(
                f"airlock break {break_id} cannot be cleared by participating agent {viewer}; "
                f"requires {brk['escalation_target']}"
            )
        if v_proj in (brk["src_project"], brk["dst_project"]):
            raise PermissionError(
                f"airlock break {break_id} cannot be cleared by project {v_proj}; "
                f"requires independent {brk['escalation_target']}"
            )
        if kind != "higher_layer" or viewer != brk.get("higher_layer"):
            raise PermissionError(
                f"airlock break {break_id} requires {brk['escalation_target']}; agent {viewer} is not authorized"
            )
        resolved_by = viewer
    elif is_owner:
        resolved_by = (str(payload.get("member") or "owner").strip() or "owner")
    else:
        raise PermissionError(f"airlock break {break_id} resolution requires authenticated {brk['escalation_target']}")

    votes = list(brk.get("votes") or [])
    if kind == "human_committee":
        members = list(brk.get("committee") or ["owner"])
        quorum = max(1, int(brk.get("quorum") or 1))
        if resolved_by not in members:
            raise PermissionError(f"member {resolved_by!r} is not in human operators committee {members}")
        votes = [v for v in votes if v.get("member") != resolved_by]
        votes.append({"member": resolved_by, "decision": decision, "resolution": resolution, "at": now()})
        matching = [v for v in votes if v.get("decision") == decision]
        if len(matching) < quorum:
            s.x("UPDATE airlock_breaks SET votes=? WHERE id=? AND state='open'", (json.dumps(votes), break_id))
            return get_break(s, break_id)
        final_by = ",".join(v["member"] for v in matching)
    else:
        votes.append({"member": resolved_by, "decision": decision, "resolution": resolution, "at": now()})
        final_by = resolved_by

    resolved_at = now()
    final_state = "resolved"
    with s.tx():
        s.db.execute(
            "UPDATE airlock_breaks SET state=?, resolution=?, resolved_by=?, resolved_at=?, votes=? "
            "WHERE id=? AND state='open'",
            (final_state, f"{decision}: {resolution}", final_by, resolved_at, json.dumps(votes), break_id),
        )
        if brk.get("decision_id"):
            s.db.execute(
                "UPDATE decisions SET state='answered', answer=?, answered_at=?, answered_by=? "
                "WHERE id=? AND state='open'",
                (f"{decision}: {resolution}", resolved_at, final_by, brk["decision_id"]),
            )
        if decision == "tighten_max":
            cfg = settings(s)
            cfg["pair_bounds"][f"{brk['src_project']}->{brk['dst_project']}"] = "MAX_TIGHT"
            s.set_setting(SETTING_KEY, cfg)
        if brk.get("message_id"):
            m = s.message(brk["message_id"])
            if m:
                mm = parse_meta(m.get("airlock_meta")) or {}
                mm["break_state"] = final_state
                mm["break_resolution"] = f"{decision}: {resolution}"
                s.db.execute("UPDATE messages SET airlock_meta=? WHERE id=?", (json.dumps(mm, sort_keys=True), m["id"]))

    s.event(
        brk.get("to_agent") or brk.get("reported_by") or "owner",
        "airlock_resolved",
        f"{break_id} resolved by {final_by} ({decision}): {resolution[:200]}",
    )
    return get_break(s, break_id)


def resolve_by_decision(hub_or_store, decision_id, answer, by="owner"):
    """If the human owner answers a blocking decision linked to a single-owner airlock break, resolve it."""
    if by != "owner" or not decision_id:
        return None
    s = _store(hub_or_store)
    ensure_schema(s)
    row = s.one("SELECT id, escalation_kind FROM airlock_breaks WHERE decision_id=? AND state='open'", (decision_id,))
    if not row or row.get("escalation_kind") != "human_operator":
        return None
    ans = str(answer or "").strip()
    decision = ans if ans in ("approve_rescope", "reject_hold", "tighten_max") else "approve_rescope"
    return resolve_break(
        hub_or_store, row["id"], {"decision": decision, "resolution": ans or decision},
        actor="owner", is_owner=True,
    )
