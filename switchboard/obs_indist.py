"""Observational Indistinguishability Alert (`sb_obs_indist_v1`).

Deterministic, strictly default-OFF paired alerting engine that shouts to BOTH owner AND
investigating agent using ONE shared durable alert ID ONLY when two distinct admissible cases
in the same decision scope have EXACT identical retained observations (exact rational comparison,
matching units, decision criterion, constraints, and receipt provenance) yet imply STRICTLY
DISTINCT optimal actions or threshold outcomes ("no amount of additional computation over those
same pairwise statistics could distinguish them; we need a different observation").

Hard guards:
- Strict negative exclusions (NEVER shouts): missing/provisional data, sampling noise, near-ties,
  mere plateau, or mere co-failure with identical implied actions & outcomes.
- Explicit finite auditable witness + independent verifier (`verifier_id != producer_id`) +
  explicit `separating_observation_needed` (or explicit `"unknown"`).
- Symmetric deduplication across `(A, B) == (B, A)`, reruns, hub restarts, and agents.
- Honors DST-aware quiet hours (`23:45-07:00 America/Los_Angeles` -> queues durably for the
  07:00 wake-up brief instead of waking owner) and respects fleet `HALT`.
- Resolution ONLY via new `separating_evidence_ref` or explicit withdrawal; original witness and
  `witness_sha256` remain strictly immutable.
- Zero paid work, zero auto-launch, zero cross-project data, zero changes to `blind_review_v1`.
"""
from fractions import Fraction
import hashlib
import json
import math
import os
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import hosts, nodes
from .shape_radio import in_tz_sleep_window
from .store import epoch, iso_from_epoch, new_id, now

SCHEMA_VERSION = "sb_obs_indist_v1"
DEFAULT_QUIET_WINDOW = "23:45-07:00"
DEFAULT_QUIET_TZ = "America/Los_Angeles"
WINDOW_RX = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
ALERT_STATUSES = ("OPEN", "RESOLVED", "WITHDRAWN")
ALLOWED_MEASURED_STATUSES = frozenset({"measured", "measured_zero"})

DEFAULTS = {
    "enabled": False,
    "investigating_seat": "lead",
    "investigating_agent": "",
    "quiet_hours_window": DEFAULT_QUIET_WINDOW,
    "quiet_hours_tz": DEFAULT_QUIET_TZ,
    "require_adjudicated": True,
    "require_independent_verifier": True,
}

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "default_enabled": False,
    "exact_rational_obs_equality": True,
    "symmetric_case_order_dedupe": True,
    "distinct_implied_action_or_outcome_required": True,
    "independent_verifier_ne_producer_required": True,
    "excludes_missing_provisional_noise_plateau_cofailure": True,
    "honors_quiet_hours_wake_brief": True,
    "respects_halt": True,
    "immutable_witness_on_resolve_or_withdraw": True,
    "paired_shared_alert_id": True,
    "auto_launch": False,
    "paid_work": False,
    "cross_project_data": False,
    "modifies_blind_review": False,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS obs_indist_config (
  project TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  investigating_seat TEXT NOT NULL DEFAULT 'lead',
  investigating_agent TEXT NOT NULL DEFAULT '',
  quiet_hours_window TEXT NOT NULL DEFAULT '23:45-07:00',
  quiet_hours_tz TEXT NOT NULL DEFAULT 'America/Los_Angeles',
  require_adjudicated INTEGER NOT NULL DEFAULT 1,
  require_independent_verifier INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner'
);

CREATE TABLE IF NOT EXISTS obs_indist_alerts (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  decision_scope_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN',
  case_a_id TEXT NOT NULL,
  case_b_id TEXT NOT NULL,
  obs_vector_sha256 TEXT NOT NULL,
  witness_sha256 TEXT NOT NULL,
  witness_json TEXT NOT NULL,
  separating_observation_needed TEXT NOT NULL,
  producer_id TEXT NOT NULL DEFAULT '',
  verifier_id TEXT NOT NULL DEFAULT '',
  verification_ref TEXT NOT NULL DEFAULT '',
  owner_delivery_state TEXT NOT NULL DEFAULT 'pending',
  owner_notified_at TEXT NOT NULL DEFAULT '',
  owner_wake_due_at TEXT NOT NULL DEFAULT '',
  agent_target TEXT NOT NULL DEFAULT '',
  agent_delivery_state TEXT NOT NULL DEFAULT 'pending',
  agent_notified_at TEXT NOT NULL DEFAULT '',
  resolution_kind TEXT NOT NULL DEFAULT '',
  separating_evidence_ref TEXT NOT NULL DEFAULT '',
  resolution_note TEXT NOT NULL DEFAULT '',
  resolved_at TEXT NOT NULL DEFAULT '',
  resolved_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, fingerprint)
);
CREATE INDEX IF NOT EXISTS obs_indist_alerts_proj_st
  ON obs_indist_alerts(project, status, owner_delivery_state, created_at);

CREATE TABLE IF NOT EXISTS obs_indist_events (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  alert_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS obs_indist_events_proj ON obs_indist_events(project, created_at);
"""


def _json_loads(s, default):
    if isinstance(s, (dict, list)):
        return s
    try:
        v = json.loads(s or "")
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _strict_bool(v, field_name):
    if not isinstance(v, bool):
        raise ValueError(f"{field_name} must be a strict JSON boolean (true/false), got {type(v).__name__}({v!r})")
    return v


def _strict_opt_bool(v, field_name):
    if v is None:
        return None
    return _strict_bool(v, field_name)


def ensure_schema(store):
    """Idempotently create Switchboard Observational Indistinguishability Alert tables."""
    with store.lock:
        store.db.executescript(SCHEMA)


def _log_event(store, project, kind, *, alert_id="", detail=None, ts=None):
    store.x(
        "INSERT INTO obs_indist_events(id,project,alert_id,kind,detail_json,created_at) VALUES(?,?,?,?,?,?)",
        (new_id("oiev"), project, alert_id or "", kind,
         json.dumps(detail or {}, ensure_ascii=False, default=str), ts or now()),
    )


def _is_halted(hub):
    try:
        if hosts.halt_state(hub):
            return True
    except Exception:
        pass
    try:
        if os.path.exists(os.path.join(hub.s.state_dir, "HALT")):
            return True
    except Exception:
        pass
    return False


def _validate_tz(tz_name):
    t = str(tz_name or DEFAULT_QUIET_TZ).strip() or DEFAULT_QUIET_TZ
    try:
        ZoneInfo(t)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ValueError(f"invalid IANA timezone {t!r}: {e}")
    return t


# ---------- Config ----------

def _cfg_view(row, project):
    if not row:
        c = dict(DEFAULTS)
        c["project"] = project
        c["configured"] = False
        c["updated_at"] = ""
        c["actor"] = ""
        return c
    return {
        "project": project,
        "configured": True,
        "enabled": bool(row["enabled"]),
        "investigating_seat": row["investigating_seat"] or "lead",
        "investigating_agent": row["investigating_agent"] or "",
        "quiet_hours_window": row["quiet_hours_window"] or DEFAULT_QUIET_WINDOW,
        "quiet_hours_tz": row["quiet_hours_tz"] or DEFAULT_QUIET_TZ,
        "require_adjudicated": bool(row["require_adjudicated"]),
        "require_independent_verifier": bool(row["require_independent_verifier"]),
        "updated_at": row["updated_at"] or "",
        "actor": row["actor"] or "",
    }


def get_config(store, project):
    """Return project observational indistinguishability alert config (strictly default OFF)."""
    ensure_schema(store)
    row = store.one("SELECT * FROM obs_indist_config WHERE project=?", (project,))
    return _cfg_view(row, project)


def set_config(store, project, body, *, actor="owner"):
    """Update project-scoped config with fail-closed validation."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("config body must be a JSON object")
    cur = get_config(store, project)
    enabled = _strict_opt_bool(body.get("enabled"), "enabled")
    enabled = cur["enabled"] if enabled is None else enabled

    seat = cur["investigating_seat"]
    if body.get("investigating_seat") is not None:
        seat = nodes.norm_role(str(body["investigating_seat"]).strip())
    inv_agent = cur["investigating_agent"] if "investigating_agent" not in body or body["investigating_agent"] is None else str(body["investigating_agent"]).strip()
    if inv_agent:
        ag = store.agent(inv_agent)
        if ag and (ag.get("project") or "") != project:
            raise ValueError(f"investigating_agent {inv_agent!r} belongs to another project (cross-project forbidden)")

    win = cur["quiet_hours_window"] if "quiet_hours_window" not in body or body["quiet_hours_window"] is None else str(body["quiet_hours_window"]).strip()
    if win and not WINDOW_RX.fullmatch(win):
        raise ValueError("quiet_hours_window must be HH:MM-HH:MM (24h, e.g. 23:45-07:00) or empty")
    tz = _validate_tz(body["quiet_hours_tz"]) if "quiet_hours_tz" in body and body["quiet_hours_tz"] is not None else _validate_tz(cur["quiet_hours_tz"])

    req_adj = _strict_opt_bool(body.get("require_adjudicated"), "require_adjudicated")
    req_adj = cur["require_adjudicated"] if req_adj is None else req_adj
    req_ver = _strict_opt_bool(body.get("require_independent_verifier"), "require_independent_verifier")
    req_ver = cur["require_independent_verifier"] if req_ver is None else req_ver
    if not req_ver:
        raise ValueError("require_independent_verifier cannot be disabled")

    ts = now()
    with store.tx():
        store.x(
            """INSERT INTO obs_indist_config(
                 project, enabled, investigating_seat, investigating_agent,
                 quiet_hours_window, quiet_hours_tz, require_adjudicated,
                 require_independent_verifier, updated_at, actor
               ) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project) DO UPDATE SET
                 enabled=excluded.enabled,
                 investigating_seat=excluded.investigating_seat,
                 investigating_agent=excluded.investigating_agent,
                 quiet_hours_window=excluded.quiet_hours_window,
                 quiet_hours_tz=excluded.quiet_hours_tz,
                 require_adjudicated=excluded.require_adjudicated,
                 require_independent_verifier=excluded.require_independent_verifier,
                 updated_at=excluded.updated_at,
                 actor=excluded.actor""",
            (project, int(enabled), seat, inv_agent, win, tz, int(req_adj), int(req_ver), ts, actor),
        )
        _log_event(store, project, "config_set", detail={
            "enabled": enabled, "investigating_seat": seat, "investigating_agent": inv_agent,
            "quiet_hours_window": win, "quiet_hours_tz": tz, "actor": actor,
        }, ts=ts)
    return get_config(store, project)


# ---------- Exact Retained Observation Canonicalization & Strict Witness Validation ----------

def _canonicalize_exact_value(v, path="$"):
    """Canonicalize nested joint/marginal observations with exact rational Fraction for numbers.

    Rejects None/NaN/Inf (missing data MUST NOT match as equal!) and preserves exact rational equality
    (1 == 1.0 == "1.00") with ZERO float epsilon / ZERO fuzzy matching.
    """
    if v is None:
        raise ValueError(f"missing/null value inside retained_observations at {path}")
    if isinstance(v, bool):
        return {"t": "bool", "v": v}
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"non-finite number inside retained_observations at {path}")
        fr = Fraction(str(v))
        return {"t": "num", "v": f"{fr.numerator}/{fr.denominator}"}
    if isinstance(v, str):
        s = v.strip()
        if not s:
            raise ValueError(f"empty string inside retained_observations at {path}")
        # If string looks purely numeric, canonicalize as exact rational Fraction too (bounded exponent)
        m_num = re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE]([+-]?\d+))?", s)
        if m_num:
            if len(s) > 64 or (m_num.group(1) and abs(int(m_num.group(1))) > 300):
                raise ValueError(f"numeric magnitude/length out of bounds inside retained_observations at {path}")
            fr = Fraction(s)
            return {"t": "num", "v": f"{fr.numerator}/{fr.denominator}"}
        return {"t": "str", "v": s}
    if isinstance(v, list):
        if not v:
            raise ValueError(f"empty list inside retained_observations at {path}")
        return {"t": "list", "v": [_canonicalize_exact_value(x, f"{path}[{i}]") for i, x in enumerate(v)]}
    if isinstance(v, dict):
        if not v:
            raise ValueError(f"empty dict inside retained_observations at {path}")
        return {"t": "dict", "v": {str(k): _canonicalize_exact_value(v[k], f"{path}.{k}") for k in sorted(v.keys(), key=str)}}
    raise ValueError(f"unsupported type {type(v).__name__} inside retained_observations at {path}")


def _validate_case(raw, label):
    if not isinstance(raw, dict):
        return None, f"{label}_not_object"
    cid = str(raw.get("case_id") or "").strip()
    if not cid:
        return None, f"{label}_missing_case_id"
    # Strict negative exclusions: missing, provisional, sampling noise, non-admissible!
    adm = raw.get("admissible")
    if adm is not True:
        return None, f"{label}_not_admissible"
    if raw.get("is_provisional") is True:
        return None, f"{label}_provisional_excluded"
    if raw.get("is_provisional") is not None and not isinstance(raw.get("is_provisional"), bool):
        return None, f"{label}_invalid_is_provisional_bool"
    if raw.get("sampling_noise_only") is True:
        return None, f"{label}_sampling_noise_excluded"
    if raw.get("sampling_noise_only") is not None and not isinstance(raw.get("sampling_noise_only"), bool):
        return None, f"{label}_invalid_sampling_noise_bool"
    obs_st = str(raw.get("observation_status") or "").strip().lower()
    if obs_st not in ALLOWED_MEASURED_STATUSES:
        return None, f"{label}_observation_status_excluded({obs_st or 'missing'})"
    if raw.get("missing_fields"):
        return None, f"{label}_missing_fields_present"

    rref = str(raw.get("receipt_ref") or "").strip()
    if not rref:
        return None, f"{label}_missing_receipt_ref"
    act = str(raw.get("implied_action") or "").strip()
    outc = str(raw.get("threshold_outcome") or "").strip()
    if not act and not outc:
        return None, f"{label}_missing_implied_action_and_threshold_outcome"

    units = str(raw.get("units") or "").strip()
    crit = str(raw.get("decision_criterion") or "").strip()
    cons = raw.get("constraints")
    if not units:
        return None, f"{label}_missing_units"
    if not crit:
        return None, f"{label}_missing_decision_criterion"
    if cons is None or not isinstance(cons, (list, dict)):
        return None, f"{label}_missing_or_invalid_constraints"

    ret_obs = raw.get("retained_observations")
    if ret_obs is None or not isinstance(ret_obs, (dict, list)) or len(ret_obs) == 0:
        return None, f"{label}_missing_retained_observations"
    try:
        canon_obs = _canonicalize_exact_value(ret_obs, f"{label}.retained_observations")
    except ValueError as e:
        return None, f"{label}_invalid_retained_observations({e})"

    canon_cons = _canon(sorted(cons, key=_canon) if isinstance(cons, list) else cons)
    return {
        "case_id": cid,
        "admissible": True,
        "observation_status": obs_st,
        "receipt_ref": rref,
        "implied_action": act,
        "threshold_outcome": outc,
        "units": units,
        "units_norm": units.lower(),
        "decision_criterion": crit,
        "constraints": cons,
        "constraints_canon": canon_cons,
        "retained_observations": ret_obs,
        "retained_observations_canon": canon_obs,
        "obs_sha256": _sha256(_canon(canon_obs)),
    }, ""


def evaluate_witness(project, body, cfg):
    """Fail-closed evaluation of an observational indistinguishability witness.

    Returns `{"ok": True, "fingerprint", "witness", "witness_sha256", ...}` on valid trigger, or
    `{"ok": False, "excluded_reason": ..., "details": ...}` on any negative exclusion.
    """
    if not isinstance(body, dict):
        return {"ok": False, "excluded_reason": "payload_not_object"}

    division = str(body.get("division") or "").strip()
    scope_id = str(body.get("decision_scope_id") or "").strip()
    if not division or not scope_id:
        return {"ok": False, "excluded_reason": "missing_division_or_decision_scope_id"}

    if body.get("sampling_noise_only") is True:
        return {"ok": False, "excluded_reason": "sampling_noise_excluded"}
    if body.get("sampling_noise_only") is not None and not isinstance(body.get("sampling_noise_only"), bool):
        return {"ok": False, "excluded_reason": "invalid_sampling_noise_bool"}
    for flag_k, reason_k in (("is_plateau", "plateau_excluded"), ("co_failure_only", "cofailure_excluded")):
        fv = body.get(flag_k)
        if fv is True:
            return {"ok": False, "excluded_reason": reason_k}
        if fv is not None and not isinstance(fv, bool):
            return {"ok": False, "excluded_reason": f"invalid_{flag_k}_bool"}

    raw_a, raw_b = body.get("case_a"), body.get("case_b")
    for lbl, rcase in (("case_a", raw_a), ("case_b", raw_b)):
        if isinstance(rcase, dict):
            c_div = str(rcase.get("division") or "").strip()
            c_sc = str(rcase.get("decision_scope_id") or "").strip()
            if c_div and c_div != division:
                return {"ok": False, "excluded_reason": f"{lbl}_division_mismatch"}
            if c_sc and c_sc != scope_id:
                return {"ok": False, "excluded_reason": f"{lbl}_decision_scope_mismatch"}

    ca, err_a = _validate_case(raw_a, "case_a")
    if err_a:
        return {"ok": False, "excluded_reason": err_a}
    cb, err_b = _validate_case(raw_b, "case_b")
    if err_b:
        return {"ok": False, "excluded_reason": err_b}

    if ca["case_id"] == cb["case_id"]:
        return {"ok": False, "excluded_reason": "same_case_id"}

    # Strict scope matching: units, decision_criterion, constraints MUST match identically!
    if ca["units_norm"] != cb["units_norm"]:
        return {"ok": False, "excluded_reason": "mismatched_units", "details": [ca["units"], cb["units"]]}
    if ca["decision_criterion"] != cb["decision_criterion"]:
        return {"ok": False, "excluded_reason": "mismatched_decision_criterion"}
    if ca["constraints_canon"] != cb["constraints_canon"]:
        return {"ok": False, "excluded_reason": "mismatched_constraints"}

    # EXACT retained observation equality (exact Fraction, ZERO tolerance/fuzzy matching!)
    if ca["obs_sha256"] != cb["obs_sha256"]:
        return {
            "ok": False,
            "excluded_reason": "retained_observations_not_identically_equal",
            "details": {"case_a_obs_sha256": ca["obs_sha256"][:16], "case_b_obs_sha256": cb["obs_sha256"][:16]},
        }

    # STRICTLY DISTINCT implied optimal action OR threshold outcome populated on BOTH sides!
    # Excludes mere plateau, mere co-failure, and partial/blank asymmetric fields (A has action, B blank).
    distinct_action = bool(ca["implied_action"] and cb["implied_action"] and ca["implied_action"] != cb["implied_action"])
    distinct_outcome = bool(ca["threshold_outcome"] and cb["threshold_outcome"] and ca["threshold_outcome"] != cb["threshold_outcome"])
    if not (distinct_action or distinct_outcome):
        return {
            "ok": False,
            "excluded_reason": "no_both_populated_distinct_implied_action_or_outcome",
            "details": {
                "case_a": {"implied_action": ca["implied_action"], "threshold_outcome": ca["threshold_outcome"]},
                "case_b": {"implied_action": cb["implied_action"], "threshold_outcome": cb["threshold_outcome"]},
            },
        }

    # Separating observation needed MUST be explicit string or explicit "unknown"
    sep_obs = str(body.get("separating_observation_needed") or "").strip()
    if not sep_obs:
        return {"ok": False, "excluded_reason": "missing_separating_observation_needed_or_explicit_unknown"}

    # Adjudicated & independent verifier checks (strict JSON bool + verifier_id != producer_id!)
    adj = body.get("adjudicated")
    if adj is not None and not isinstance(adj, bool):
        return {"ok": False, "excluded_reason": "invalid_adjudicated_bool"}
    if cfg.get("require_adjudicated", True) and adj is not True:
        return {"ok": False, "excluded_reason": "unadjudicated_witness_excluded"}

    prod_id = str(body.get("producer_id") or body.get("author_id") or "").strip()
    ver_id = str(body.get("verifier_id") or "").strip()
    ver_ref = str(body.get("verification_ref") or "").strip()
    if cfg.get("require_independent_verifier", True):
        if not prod_id or not ver_id or not ver_ref:
            return {"ok": False, "excluded_reason": "missing_independent_verifier_or_producer_or_ref"}
        if ver_id.lower() == prod_id.lower():
            return {"ok": False, "excluded_reason": "verifier_id_equals_producer_id"}

    # Canonical symmetric ordering (A, B) == (B, A)!!
    pair = sorted([ca, cb], key=lambda c: c["case_id"])
    c0, c1 = pair[0], pair[1]

    witness = {
        "schema": SCHEMA_VERSION,
        "project": project,
        "division": division,
        "decision_scope_id": scope_id,
        "case_pair": [c0["case_id"], c1["case_id"]],
        "units": c0["units"],
        "decision_criterion": c0["decision_criterion"],
        "constraints": c0["constraints"],
        "exact_retained_observations": c0["retained_observations"],
        "obs_vector_sha256": c0["obs_sha256"],
        "implied_cases": [
            {
                "case_id": c0["case_id"],
                "implied_action": c0["implied_action"],
                "threshold_outcome": c0["threshold_outcome"],
                "receipt_ref": c0["receipt_ref"],
                "observation_status": c0["observation_status"],
            },
            {
                "case_id": c1["case_id"],
                "implied_action": c1["implied_action"],
                "threshold_outcome": c1["threshold_outcome"],
                "receipt_ref": c1["receipt_ref"],
                "observation_status": c1["observation_status"],
            },
        ],
        "separating_observation_needed": sep_obs,
        "adjudicated": bool(adj),
        "producer_id": prod_id,
        "verifier_id": ver_id,
        "verification_ref": ver_ref,
    }
    witness_sha = _sha256(_canon(witness))
    # Symmetric fingerprint independent of submission order, producer, or rerun!
    fp = _sha256(_canon({
        "v": 1,
        "project": project,
        "division": division,
        "decision_scope_id": scope_id,
        "case_pair": [c0["case_id"], c1["case_id"]],
        "obs_vector_sha256": c0["obs_sha256"],
        "units": c0["units_norm"],
        "decision_criterion": c0["decision_criterion"],
        "constraints_canon": c0["constraints_canon"],
        "implied": [
            (c0["case_id"], c0["implied_action"], c0["threshold_outcome"]),
            (c1["case_id"], c1["implied_action"], c1["threshold_outcome"]),
        ],
    }))[:24]

    return {
        "ok": True,
        "fingerprint": fp,
        "division": division,
        "decision_scope_id": scope_id,
        "case_a_id": c0["case_id"],
        "case_b_id": c1["case_id"],
        "obs_vector_sha256": c0["obs_sha256"],
        "witness": witness,
        "witness_sha256": witness_sha,
        "separating_observation_needed": sep_obs,
        "producer_id": prod_id,
        "verifier_id": ver_id,
        "verification_ref": ver_ref,
    }


# ---------- Paired Delivery (Owner + Investigating Agent, Quiet-Hours & HALT Safe) ----------

def _resolve_investigating_agent(hub, project, cfg):
    """Resolve target investigating agent without ever waking an idle/paused/stopped seat."""
    explicit = (cfg.get("investigating_agent") or "").strip()
    aid = explicit
    seat_live = False
    if not aid:
        st = nodes.seats(hub, project)
        want = cfg.get("investigating_seat") or "lead"
        for s in st.get("seats") or []:
            if s["role"] == want and s.get("agent"):
                aid = s["agent"]
                seat_live = (s.get("state") == "live")
                break
    ag = hub.s.agent(aid) if aid else None
    same_proj = bool(ag and (ag.get("project") or "") == project)
    if explicit and same_proj:
        seat_live = True
    agent_live = bool(
        aid and seat_live and same_proj
        and not ag.get("gone") and not ag.get("paused") and not ag.get("ghost")
        and (ag.get("state") or "idle").lower() not in ("stopped", "collapsed", "stood_down")
    )
    return {"agent": aid or "", "agent_live": agent_live}


def _format_alert_text(alert_id, ev):
    w = ev["witness"]
    c0, c1 = w["implied_cases"][0], w["implied_cases"][1]
    return (
        f"[OBSERVATIONAL INDISTINGUISHABILITY ALERT {alert_id}] {w['project']}/{w['division']} "
        f"(scope={w['decision_scope_id']}): cases {c0['case_id']} vs {c1['case_id']} share EXACT "
        f"retained observations (obs_sha={w['obs_vector_sha256'][:12]}, units={w['units']}, "
        f"criterion={w['decision_criterion']}) yet imply distinct outcomes "
        f"[{c0['implied_action']}/{c0['threshold_outcome']} vs {c1['implied_action']}/{c1['threshold_outcome']}]. "
        f"No further compute over these same stats can distinguish them. "
        f"Separating observation needed: {w['separating_observation_needed']} | "
        f"Receipts: {c0['receipt_ref']}, {c1['receipt_ref']} | Verifier: {w['verifier_id']} ({w['verification_ref']}). "
        f"Resolve via `sb obs-indist resolve {alert_id} --separating-ref <REF>` or `withdraw`."
    )


def submit_witness(hub, project, body, *, dry_run=False, actor="owner", now_s=None, ignore_opt_in=False):
    """Evaluate and (when opted-in and not dry_run) symmetrically dedupe & deliver a shared paired alert."""
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    ts = iso_from_epoch(now_ep)
    if not dry_run:
        ignore_opt_in = False

    cfg = get_config(store, project)
    ev = evaluate_witness(project, body, cfg)
    halted = _is_halted(hub)
    in_quiet, wake_ep = in_tz_sleep_window(cfg["quiet_hours_window"], cfg["quiet_hours_tz"], now_ep)
    wake_iso = iso_from_epoch(wake_ep) if (in_quiet and wake_ep is not None) else ""
    target = _resolve_investigating_agent(hub, project, cfg)

    if not ev["ok"]:
        return {
            "schema": SCHEMA_VERSION,
            "project": project,
            "dry_run": bool(dry_run),
            "enabled": cfg["enabled"],
            "triggered": False,
            "excluded_reason": ev["excluded_reason"],
            "details": ev.get("details"),
            "owner_notified": False,
            "agent_notified": False,
            "boundaries": dict(BOUNDARIES),
        }

    # Check existing symmetric duplicate BEFORE any delivery!
    existing = store.one("SELECT * FROM obs_indist_alerts WHERE project=? AND fingerprint=?", (project, ev["fingerprint"]))
    if existing:
        return {
            "schema": SCHEMA_VERSION,
            "project": project,
            "dry_run": bool(dry_run),
            "enabled": cfg["enabled"],
            "triggered": True,
            "idempotent": True,
            "alert": _alert_view(existing),
            "owner_notified": False,
            "agent_notified": False,
            "boundaries": dict(BOUNDARIES),
        }

    if halted:
        o_plan = "held_halt"
        a_plan = "held_halt"
    elif in_quiet:
        o_plan = "queued_for_0700_wake_brief"
        a_plan = "live_paired_delivered" if target["agent_live"] else "queued_on_alert"
    else:
        o_plan = "live_paired_delivered"
        a_plan = "live_paired_delivered" if target["agent_live"] else "queued_on_alert"

    if dry_run or (not cfg["enabled"] and not ignore_opt_in):
        return {
            "schema": SCHEMA_VERSION,
            "project": project,
            "dry_run": bool(dry_run),
            "enabled": cfg["enabled"],
            "triggered": True,
            "would_alert": bool(cfg["enabled"] or ignore_opt_in),
            "reason": ("dry_run_preview" if dry_run else "disabled_by_default_opt_in_required"),
            "fingerprint": ev["fingerprint"],
            "witness_sha256": ev["witness_sha256"],
            "witness": ev["witness"],
            "halted": halted,
            "quiet_hours_active": bool(in_quiet),
            "owner_wake_due_at": wake_iso,
            "planned_owner_delivery": o_plan,
            "planned_agent_target": target["agent"],
            "planned_agent_delivery": a_plan,
            "owner_notified": False,
            "agent_notified": False,
            "boundaries": dict(BOUNDARIES),
        }

    # Atomic SQLite CAS insert on UNIQUE(project, fingerprint) so concurrent/replayed submits never duplicate!
    alert_id = new_id("oia")
    inserted = False
    with store.tx():
        again = store.one("SELECT * FROM obs_indist_alerts WHERE project=? AND fingerprint=?", (project, ev["fingerprint"]))
        if again:
            return {
                "schema": SCHEMA_VERSION, "project": project, "dry_run": False, "enabled": cfg["enabled"],
                "triggered": True, "idempotent": True, "alert": _alert_view(again),
                "owner_notified": False, "agent_notified": False, "boundaries": dict(BOUNDARIES),
            }
        store.x(
            """INSERT INTO obs_indist_alerts(
                 id, project, division, decision_scope_id, fingerprint, status,
                 case_a_id, case_b_id, obs_vector_sha256, witness_sha256, witness_json,
                 separating_observation_needed, producer_id, verifier_id, verification_ref,
                 owner_delivery_state, owner_notified_at, owner_wake_due_at,
                 agent_target, agent_delivery_state, agent_notified_at,
                 created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                alert_id, project, ev["division"], ev["decision_scope_id"], ev["fingerprint"], "OPEN",
                ev["case_a_id"], ev["case_b_id"], ev["obs_vector_sha256"], ev["witness_sha256"],
                _canon(ev["witness"]), ev["separating_observation_needed"],
                ev["producer_id"], ev["verifier_id"], ev["verification_ref"],
                o_plan, (ts if o_plan == "live_paired_delivered" else ""), wake_iso,
                target["agent"], a_plan, (ts if a_plan == "live_paired_delivered" else ""),
                ts, ts,
            ),
        )
        _log_event(store, project, "alert_created", alert_id=alert_id, detail={
            "fingerprint": ev["fingerprint"], "case_pair": [ev["case_a_id"], ev["case_b_id"]],
            "owner_delivery_state": o_plan, "agent_delivery_state": a_plan,
            "agent_target": target["agent"], "actor": actor,
        }, ts=ts)
        inserted = True

    owner_notified = False
    agent_notified = False
    if inserted:
        msg = _format_alert_text(alert_id, ev)
        if o_plan == "live_paired_delivered":
            # Deliver to owner via hub.notify if available (recorded in notifications with source='obs_indist')
            notify_fn = getattr(hub, "notify", None)
            if callable(notify_fn):
                try:
                    notify_fn(None, msg, kind="notify", level="need", idem=f"oia:{alert_id}",
                              project=project, source=f"obs_indist:{alert_id}")
                    owner_notified = True
                except Exception:
                    pass
            elif hasattr(store, "x"):
                try:
                    store.x(
                        "INSERT INTO notifications(id,project,agent,text,level,source,created_at) VALUES(?,?,?,?,?,?,?)",
                        (new_id("n"), project, None, msg, "need", f"obs_indist:{alert_id}", ts),
                    )
                    owner_notified = True
                except Exception:
                    pass
        if a_plan == "live_paired_delivered" and target["agent"] and hasattr(store, "enqueue"):
            try:
                store.enqueue(target["agent"], msg, frm="system", idem=f"oia:{alert_id}", sterile=True)
                agent_notified = True
            except Exception:
                pass

    row = store.one("SELECT * FROM obs_indist_alerts WHERE id=?", (alert_id,))
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "dry_run": False,
        "enabled": cfg["enabled"],
        "triggered": True,
        "idempotent": False,
        "alert": _alert_view(row),
        "owner_notified": owner_notified,
        "agent_notified": agent_notified,
        "boundaries": dict(BOUNDARIES),
    }


def tick(hub, project=None, *, dry_run=False, now_s=None):
    """Flush quiet-hours queued alerts into the 07:00 wake-up brief when daytime arrives (0 new timers, HALT-safe)."""
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    ts = iso_from_epoch(now_ep)
    if _is_halted(hub):
        return {"schema": SCHEMA_VERSION, "dry_run": bool(dry_run), "halted": True, "flushed": []}

    sql = "SELECT * FROM obs_indist_alerts WHERE status='OPEN' AND owner_delivery_state='queued_for_0700_wake_brief'"
    args = []
    if project:
        sql += " AND project=?"
        args.append(project)
    rows = store.q(sql + " ORDER BY created_at ASC", tuple(args))
    flushed = []
    for r in rows:
        cfg = get_config(store, r["project"])
        if not cfg["enabled"]:
            continue
        due_ep = epoch(r["owner_wake_due_at"]) if r.get("owner_wake_due_at") else None
        in_quiet, _ = in_tz_sleep_window(cfg["quiet_hours_window"], cfg["quiet_hours_tz"], now_ep)
        due_now = (not in_quiet) and (due_ep is None or now_ep >= due_ep)
        if not due_now:
            continue
        if not dry_run:
            with store.tx():
                cur = store.x(
                    "UPDATE obs_indist_alerts SET owner_delivery_state='delivered_in_0700_wake_brief', "
                    "owner_notified_at=?, updated_at=? WHERE id=? AND owner_delivery_state='queued_for_0700_wake_brief'",
                    (ts, ts, r["id"]),
                )
                if cur.rowcount == 1:
                    _log_event(store, r["project"], "wake_brief_flushed", alert_id=r["id"],
                               detail={"owner_wake_due_at": r["owner_wake_due_at"]}, ts=ts)
                    flushed.append({"alert_id": r["id"], "project": r["project"], "status": "delivered_in_0700_wake_brief"})
            if flushed and flushed[-1]["alert_id"] == r["id"]:
                w = _json_loads(r["witness_json"], {})
                msg = _format_alert_text(r["id"], {"witness": w})
                notify_fn = getattr(hub, "notify", None)
                if callable(notify_fn):
                    try:
                        notify_fn(None, msg, kind="notify", level="need", idem=f"oia-wake:{r['id']}",
                                  project=r["project"], source=f"obs_indist_wake:{r['id']}")
                    except Exception:
                        pass
                elif hasattr(store, "x"):
                    try:
                        store.x(
                            "INSERT INTO notifications(id,project,agent,text,level,source,created_at) VALUES(?,?,?,?,?,?,?)",
                            (new_id("n"), r["project"], None, msg, "need", f"obs_indist_wake:{r['id']}", ts),
                        )
                    except Exception:
                        pass
        else:
            flushed.append({"alert_id": r["id"], "project": r["project"], "status": "would_flush_wake_brief"})
    return {"schema": SCHEMA_VERSION, "dry_run": bool(dry_run), "halted": False, "flushed": flushed}


# ---------- Immutable-Witness Resolution / Withdrawal & Read Views ----------

def resolve_alert(store, project, alert_id, action, *, separating_evidence_ref="", reason="", actor="owner"):
    """Resolve ONLY via new `separating_evidence_ref` or explicit `withdraw`; original witness stays immutable."""
    ensure_schema(store)
    act = (action or "").strip().lower()
    if act not in ("resolve", "withdraw"):
        raise ValueError("action must be 'resolve' or 'withdraw'")
    sep_ref = str(separating_evidence_ref or "").strip()
    note = str(reason or "").strip()[:400]
    if act == "resolve" and not sep_ref:
        raise ValueError("resolve requires a non-empty separating_evidence_ref")
    if act == "withdraw" and not note:
        raise ValueError("withdraw requires an explicit reason")

    ts = now()
    with store.tx():
        row = store.one("SELECT * FROM obs_indist_alerts WHERE id=? AND project=?", (alert_id, project))
        if not row:
            raise LookupError(f"obs_indist alert {alert_id!r} not found in project {project!r}")
        if row["status"] != "OPEN":
            raise ValueError(f"alert {alert_id!r} is already {row['status']} (terminal records are immutable)")
        if act == "resolve":
            w_obj = _json_loads(row["witness_json"], {})
            prior_refs = {str(row["verification_ref"] or "").strip()}
            for ic in (w_obj.get("implied_cases") or []):
                if isinstance(ic, dict) and ic.get("receipt_ref"):
                    prior_refs.add(str(ic["receipt_ref"]).strip())
            if sep_ref in prior_refs:
                raise ValueError("separating_evidence_ref must be a NEW reference distinct from witness receipt/verification refs")
        new_st = "RESOLVED" if act == "resolve" else "WITHDRAWN"
        # NEVER touch witness_json, witness_sha256, obs_vector_sha256, or fingerprint!
        store.x(
            "UPDATE obs_indist_alerts SET status=?, resolution_kind=?, separating_evidence_ref=?, "
            "resolution_note=?, resolved_at=?, resolved_by=?, updated_at=? WHERE id=?",
            (new_st, act, sep_ref if act == "resolve" else row["separating_evidence_ref"],
             note, ts, actor, ts, alert_id),
        )
        _log_event(store, project, f"alert_{act}", alert_id=alert_id, detail={
            "status": new_st, "separating_evidence_ref": sep_ref, "reason": note, "actor": actor,
        }, ts=ts)
    return _alert_view(store.one("SELECT * FROM obs_indist_alerts WHERE id=?", (alert_id,)))


def _alert_view(r):
    return {
        "id": r["id"],
        "project": r["project"],
        "division": r["division"],
        "decision_scope_id": r["decision_scope_id"],
        "fingerprint": r["fingerprint"],
        "status": r["status"],
        "case_pair": [r["case_a_id"], r["case_b_id"]],
        "obs_vector_sha256": r["obs_vector_sha256"],
        "witness_sha256": r["witness_sha256"],
        "witness": _json_loads(r["witness_json"], {}),
        "separating_observation_needed": r["separating_observation_needed"],
        "producer_id": r["producer_id"],
        "verifier_id": r["verifier_id"],
        "verification_ref": r["verification_ref"],
        "owner_delivery_state": r["owner_delivery_state"],
        "owner_notified_at": r["owner_notified_at"],
        "owner_wake_due_at": r["owner_wake_due_at"],
        "agent_target": r["agent_target"],
        "agent_delivery_state": r["agent_delivery_state"],
        "agent_notified_at": r["agent_notified_at"],
        "resolution_kind": r["resolution_kind"],
        "separating_evidence_ref": r["separating_evidence_ref"],
        "resolution_note": r["resolution_note"],
        "resolved_at": r["resolved_at"],
        "resolved_by": r["resolved_by"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def wake_brief_view(store, project):
    """Return quiet-hours queued & open observational indistinguishability alerts for the 07:00 wake brief."""
    ensure_schema(store)
    rows = store.q(
        "SELECT * FROM obs_indist_alerts WHERE project=? AND status='OPEN' "
        "ORDER BY created_at DESC LIMIT 20",
        (project,),
    )
    items = [_alert_view(r) for r in rows]
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "open_count": len(items),
        "queued_for_wake_brief_count": sum(1 for x in items if x["owner_delivery_state"] == "queued_for_0700_wake_brief"),
        "alerts": items,
        "boundaries": dict(BOUNDARIES),
    }


def status_view(hub, project, *, include_all=False, limit=20):
    """Project-scoped observational indistinguishability alert status & durable alert list."""
    store = hub.s
    ensure_schema(store)
    cfg = get_config(store, project)
    where = "" if include_all else " AND status='OPEN'"
    rows = store.q(
        f"SELECT * FROM obs_indist_alerts WHERE project=?{where} ORDER BY created_at DESC LIMIT ?",
        (project, max(1, min(int(limit or 20), 100))),
    )
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "config": cfg,
        "investigating_target": _resolve_investigating_agent(hub, project, cfg),
        "boundaries": dict(BOUNDARIES),
        "alerts": [_alert_view(r) for r in rows],
    }
