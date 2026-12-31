"""Deterministic SOP Metrics Tracking (`sb_sop_metrics_v1`).

Closed, per-(project, division) append-only ledger & deterministic replay engine for three
standard operating procedure counters (strictly read-only reporting; zero spend, zero
auto-promotion, zero changes to `shape_radio` or `blind_review` permissions):

1. Candidate paths per round:
   - Content-addressed unique `path_content_id` count for COMPLETE paths strictly within each
     FROZEN round (`recorded_at <= round_frozen_at <= adjudicated_at`).
   - Post-freeze additions CANNOT alter a frozen round's count without an explicit correction
     event (`is_correction=True` + `correction_ref`); partial/unfrozen paths are kept separate.
   - Rejects content-ID collisions (same `path_content_id` with conflicting canonical `path_spec`).
2. Cheap falsification checks across rounds:
   - `check_test_id` is strictly independent of round/attempt; rejects content-ID collisions.
   - `is_cheap` MUST be a strict JSON boolean (`isinstance(v, bool)`); NEVER defaults to `True`
     when omitted (missing cost classification emits explicit `status=unknown` and is excluded).
   - Idempotent ingest on `attempt_id` (duplicate ingest of the same `attempt_id` never inflates
     `total_cheap_attempts` or `repeat_or_reuse_count`).
3. Total experiments before first eligible threshold winner (default `>= 1%` verified improvement):
   - Exact rational `Fraction` arithmetic (zero binary float rounding drift at boundary!).
   - Strict JSON boolean validation on `independently_verified` (`"false"` / `"0"` rejected!).
   - Distinct verifier identity enforced: `verifier_id` required and `verifier_id != producer_id`.
   - Immutable chronological cutoff strictly BEFORE earliest non-retracted verified eligible
     winner `(completed_at, seq, experiment_id)`, with side-by-side `experiments_including_first_win`
     and separate `failed`/`retry` counts.
   - Retracting an earliest verified winner recomputes the cutoff deterministically on replay to
     the next non-retracted verified winner (or reverts to `none_verified_yet` / `None`).
"""
from fractions import Fraction
import hashlib
import json
import math
import re

from .store import epoch, new_id, now

SCHEMA_VERSION = "sb_sop_metrics_v1"
EVENT_KINDS = ("candidate_path", "falsification_check", "experiment", "round_freeze", "retract")
METRIC_DIRECTIONS = ("min", "max")
PATH_STATUSES = ("complete", "partial", "unknown")
FALSIFY_OUTCOMES = ("falsified", "survived", "inconclusive", "unknown")
EXPERIMENT_ATTEMPT_KINDS = ("completed", "failed", "retry", "aborted", "unknown")
SCOPE_SLUG_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "read_only_reporting": True,
    "append_only_ledger": True,
    "deterministic_replay": True,
    "exact_fraction_threshold_math": True,
    "strict_json_bool_validation": True,
    "distinct_verifier_ne_producer_enforced": True,
    "content_id_collision_rejected": True,
    "post_freeze_guard_enforced": True,
    "falsification_attempt_idempotent": True,
    "is_cheap_default_true_forbidden": True,
    "auto_promote": False,
    "auto_spend": False,
    "modifies_shape_radio": False,
    "modifies_blind_review": False,
    "missing_ids_emit_unknown_never_zero": True,
}

EVENT_CONTRACT = {
    "schema": SCHEMA_VERSION,
    "scope_naming_format": "project=<project_slug> division=<slug matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$>",
    "cli_commands": {
        "status": "sb sop status [--project P] [--division DIV] [--json]",
        "replay": "sb sop replay --division DIV [--project P]",
        "scope": "sb sop scope --division DIV --baseline N --unit U --direction min|max [--threshold 1.0] [--baseline-ref REF]",
        "round_freeze": "sb sop round-freeze --division DIV --round R [--observed-at ISO] [--adjudicated-at ISO]",
        "candidate_path": "sb sop path --division DIV --round R (--content-id ID | --spec JSON) [--path-status complete|partial|unknown] [--observed-at ISO] [--is-correction --correction-ref REF]",
        "falsification_check": "sb sop falsify --division DIV --round R (--content-id TEST_ID | --spec JSON) (--cheap | --not-cheap) [--attempt-id AID] [--outcome falsified|survived|inconclusive|unknown]",
        "experiment": "sb sop experiment --division DIV --exp-id ID --attempt-kind completed|failed|retry|aborted [--value N --unit U --baseline-ref REF --producer-id PID --verified --verifier-id VID --verification-ref REF --observed-at ISO]",
        "retract": "sb sop retract <event-id> --division DIV [--reason '...']",
    },
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sop_metric_scopes (
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  win_threshold_pct TEXT NOT NULL DEFAULT '1.0',
  baseline_value TEXT NOT NULL DEFAULT '',
  baseline_ref TEXT NOT NULL DEFAULT '',
  metric_unit TEXT NOT NULL DEFAULT '',
  metric_direction TEXT NOT NULL DEFAULT 'min',
  require_independent_verification INTEGER NOT NULL DEFAULT 1,
  frozen_rounds_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  PRIMARY KEY (project, division)
);

CREATE TABLE IF NOT EXISTS sop_metric_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  round_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  content_id TEXT NOT NULL DEFAULT '',
  attempt_id TEXT NOT NULL DEFAULT '',
  def_sha256 TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  observed_at TEXT NOT NULL DEFAULT '',
  prev_event_sha256 TEXT NOT NULL DEFAULT '',
  event_sha256 TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sop_metric_events_scope
  ON sop_metric_events(project, division, seq);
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


def _strict_opt_bool(v, field_name):
    """Strict JSON boolean validation: accepts ONLY True, False, or None (rejects 'false', '0', 1, etc.)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    raise ValueError(f"{field_name} must be a strict JSON boolean (true/false), got {type(v).__name__}({v!r})")


def _opt_fraction(v):
    """Parse finite numeric or string value into an exact rational Fraction (never float rounding drift!)."""
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        f = float(s)
        if not math.isfinite(f):
            return None
        fr = Fraction(s)
    except (ValueError, ZeroDivisionError):
        return None
    if abs(fr) > Fraction(10 ** 300):
        return None
    return fr


def _norm_num_str(v):
    if v is None or isinstance(v, bool):
        return ""
    s = str(v).strip()
    if not s:
        return ""
    if _opt_fraction(s) is None:
        raise ValueError(f"invalid finite number: {v!r}")
    return s


def ensure_schema(store):
    """Idempotently create Switchboard SOP metrics tables."""
    with store.lock:
        store.db.executescript(SCHEMA)
        ecols = {r[1] for r in store.db.execute("PRAGMA table_info(sop_metric_events)")}
        for col, decl in (("attempt_id", "TEXT NOT NULL DEFAULT ''"),
                          ("def_sha256", "TEXT NOT NULL DEFAULT ''")):
            if col not in ecols:
                store.db.execute(f"ALTER TABLE sop_metric_events ADD COLUMN {col} {decl}")


def _strip_ephemeral_test_fields(spec):
    """Strip round/attempt/timestamp keys so check_test_id is strictly independent of round & attempt."""
    if isinstance(spec, dict):
        return {
            k: _strip_ephemeral_test_fields(v)
            for k, v in spec.items()
            if str(k).strip().lower() not in ("round_id", "round", "attempt_id", "attempt", "observed_at", "timestamp")
        }
    if isinstance(spec, list):
        return [_strip_ephemeral_test_fields(x) for x in spec]
    return spec


def canonical_content_id(prefix, spec, *, strip_ephemeral=False):
    """Derive a deterministic content-addressed ID + canonical definition SHA-256."""
    s_obj = _strip_ephemeral_test_fields(spec) if strip_ephemeral else spec
    if isinstance(s_obj, str):
        raw = " ".join(s_obj.split()).strip()
        if not raw:
            return "", ""
    else:
        raw = _canon(s_obj)
        if raw in ("{}", "[]", '""', "null"):
            return "", ""
    h = _sha256(raw)
    return f"{prefix}-{h[:16]}", h


# ---------- Scopes ----------

def _scope_view(r, project, division):
    if not r:
        return {
            "project": project,
            "division": division,
            "configured": False,
            "win_threshold_pct": "1.0",
            "baseline_value": "",
            "baseline_ref": "",
            "metric_unit": "",
            "metric_direction": "",
            "require_independent_verification": True,
            "frozen_rounds": {},
            "updated_at": "",
            "actor": "",
        }
    return {
        "project": project,
        "division": division,
        "configured": True,
        "win_threshold_pct": str(r["win_threshold_pct"]),
        "baseline_value": str(r["baseline_value"]) if r["baseline_value"] is not None else "",
        "baseline_ref": r["baseline_ref"] or "",
        "metric_unit": r["metric_unit"] or "",
        "metric_direction": r["metric_direction"] or "min",
        "require_independent_verification": bool(r["require_independent_verification"]),
        "frozen_rounds": _json_loads(r["frozen_rounds_json"], {}),
        "updated_at": r["updated_at"] or "",
        "actor": r["actor"] or "",
    }


def get_scope(store, project, division):
    """Return SOP metric scope config for `(project, division)`."""
    ensure_schema(store)
    r = store.one("SELECT * FROM sop_metric_scopes WHERE project=? AND division=?", (project, division))
    return _scope_view(r, project, division)


def set_scope(store, project, division, body, *, actor="owner"):
    """Configure closed SOP scope (`win_threshold_pct`, `baseline_value`, `baseline_ref`, `metric_unit`, `metric_direction`)."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("scope body must be a JSON object")
    division = str(division or body.get("division") or "").strip()
    if not division or not SCOPE_SLUG_RX.fullmatch(division):
        raise ValueError(f"division must match {SCOPE_SLUG_RX.pattern!r}")
    cur = get_scope(store, project, division)

    thr_s = cur["win_threshold_pct"]
    if body.get("win_threshold_pct") is not None:
        thr_s = _norm_num_str(body["win_threshold_pct"])
        thr_f = _opt_fraction(thr_s)
        if thr_f is None or not (Fraction(0) < thr_f <= Fraction(10000)):
            raise ValueError("win_threshold_pct must be finite and in (0, 10000]")

    bval_s = cur["baseline_value"]
    if "baseline_value" in body:
        if body["baseline_value"] is None or body["baseline_value"] == "":
            bval_s = ""
        else:
            bval_s = _norm_num_str(body["baseline_value"])

    bref = cur["baseline_ref"] if "baseline_ref" not in body or body["baseline_ref"] is None else str(body["baseline_ref"]).strip()
    munit = cur["metric_unit"] if "metric_unit" not in body or body["metric_unit"] is None else str(body["metric_unit"]).strip()
    mdir = str(body.get("metric_direction") or cur["metric_direction"] or "min").strip().lower()
    if mdir not in METRIC_DIRECTIONS:
        raise ValueError(f"metric_direction must be one of {METRIC_DIRECTIONS}")
    req_ver = _strict_opt_bool(body.get("require_independent_verification"), "require_independent_verification")
    if req_ver is None:
        req_ver = cur["require_independent_verification"]
    if not req_ver:
        raise ValueError("require_independent_verification cannot be disabled (threshold winners must be independently verified)")

    ts = now()
    with store.tx():
        store.x(
            """INSERT INTO sop_metric_scopes(
                 project, division, win_threshold_pct, baseline_value, baseline_ref,
                 metric_unit, metric_direction, require_independent_verification,
                 frozen_rounds_json, updated_at, actor
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project, division) DO UPDATE SET
                 win_threshold_pct=excluded.win_threshold_pct,
                 baseline_value=excluded.baseline_value,
                 baseline_ref=excluded.baseline_ref,
                 metric_unit=excluded.metric_unit,
                 metric_direction=excluded.metric_direction,
                 require_independent_verification=excluded.require_independent_verification,
                 updated_at=excluded.updated_at,
                 actor=excluded.actor""",
            (project, division, thr_s, bval_s, bref, munit, mdir, int(req_ver),
             json.dumps(cur["frozen_rounds"], sort_keys=True), ts, actor),
        )
    return get_scope(store, project, division)


# ---------- Append-Only Event Ledger ----------

def _active_frozen_round_info(store, project, division, round_id):
    """Return active non-retracted round_freeze metadata `{frozen_at, adjudicated_at}` for `round_id`, or None."""
    rows = store.q(
        "SELECT id, kind, content_id, payload_json, observed_at FROM sop_metric_events "
        "WHERE project=? AND division=? AND (kind='retract' OR (kind='round_freeze' AND round_id=?)) ORDER BY seq ASC",
        (project, division, round_id),
    )
    retracted = set()
    for r in rows:
        if r["kind"] == "retract":
            tid = (r["content_id"] or _json_loads(r["payload_json"], {}).get("target_event_id") or "").strip()
            if tid:
                retracted.add(tid)
    info = None
    for r in rows:
        if r["kind"] == "round_freeze" and r["id"] not in retracted:
            p = _json_loads(r["payload_json"], {})
            info = {
                "frozen_at": r["observed_at"] or p.get("frozen_at") or "",
                "adjudicated_at": p.get("adjudicated_at") or "",
            }
    return info


def _event_view(row, *, idempotent=False):
    out = {
        "seq": row["seq"], "id": row["id"], "project": row["project"], "division": row["division"],
        "round_id": row["round_id"], "kind": row["kind"], "content_id": row["content_id"],
        "attempt_id": row["attempt_id"] if "attempt_id" in row.keys() else "",
        "def_sha256": row["def_sha256"] if "def_sha256" in row.keys() else "",
        "payload": _json_loads(row["payload_json"], {}), "observed_at": row["observed_at"],
        "prev_event_sha256": row["prev_event_sha256"], "event_sha256": row["event_sha256"],
        "actor": row["actor"], "created_at": row["created_at"],
    }
    if idempotent:
        out["idempotent"] = True
    return out


def append_event(store, project, division, kind, payload, *, round_id="", content_id="", observed_at="", actor="owner"):
    """Append one immutable hash-chained event to `sop_metric_events` with fail-closed validation.

    Enforces:
    - Strict JSON boolean validation (`independently_verified`, `is_cheap`, `complete`, `is_correction`).
    - `is_cheap` NEVER defaults to True when omitted (explicit None -> status=unknown).
    - Content-ID collision rejection (same `content_id` with conflicting canonical definition digest).
    - Post-freeze guard (cannot add post-freeze candidate path to an already-frozen round without explicit
      `is_correction=True` + non-empty `correction_ref`).
    - Idempotent ingest on falsification check `attempt_id`.
    """
    ensure_schema(store)
    division = str(division or "").strip()
    if not division or not SCOPE_SLUG_RX.fullmatch(division):
        raise ValueError(f"division must match {SCOPE_SLUG_RX.pattern!r}")
    kind = str(kind or "").strip().lower()
    if kind not in EVENT_KINDS:
        raise ValueError(f"unsupported SOP event kind {kind!r} (allowed: {EVENT_KINDS})")
    if not isinstance(payload, dict):
        raise ValueError("event payload must be a JSON object")

    round_id = str(round_id or payload.get("round_id") or "").strip()
    observed_at = str(observed_at or payload.get("observed_at") or payload.get("completed_at") or "").strip()
    if observed_at and epoch(observed_at) is None:
        raise ValueError(f"invalid ISO-8601 timestamp: {observed_at!r}")

    clean_payload = dict(payload)
    attempt_id = str(clean_payload.get("attempt_id") or "").strip()
    def_sha256 = ""

    if kind == "candidate_path":
        comp_b = _strict_opt_bool(clean_payload.get("complete"), "complete")
        if "status" in clean_payload and clean_payload["status"] is not None:
            st = str(clean_payload["status"]).strip().lower()
        elif comp_b is True:
            st = "complete"
        elif comp_b is False:
            st = "partial"
        else:
            st = "unknown"
        if st not in PATH_STATUSES:
            raise ValueError(f"path status must be one of {PATH_STATUSES}")
        clean_payload["status"] = st
        clean_payload["complete"] = (st == "complete")

        is_corr = _strict_opt_bool(clean_payload.get("is_correction"), "is_correction")
        is_corr = bool(is_corr) if is_corr is not None else False
        corr_ref = str(clean_payload.get("correction_ref") or "").strip()
        if is_corr and not corr_ref:
            raise ValueError("is_correction=true requires non-empty correction_ref")
        clean_payload["is_correction"] = is_corr
        clean_payload["correction_ref"] = corr_ref

        spec_obj = clean_payload.get("path_spec")
        if spec_obj is not None:
            derived_id, def_sha256 = canonical_content_id("path", spec_obj, strip_ephemeral=False)
            if not content_id and not clean_payload.get("path_content_id"):
                content_id = derived_id
        if not content_id and clean_payload.get("path_content_id"):
            content_id = str(clean_payload["path_content_id"]).strip()
        clean_payload["path_content_id"] = content_id
        observed_at = observed_at or now()
        clean_payload["recorded_at"] = observed_at

    elif kind == "falsification_check":
        outc = str(clean_payload.get("outcome") or "unknown").strip().lower()
        if outc not in FALSIFY_OUTCOMES:
            raise ValueError(f"falsification outcome must be one of {FALSIFY_OUTCOMES}")
        clean_payload["outcome"] = outc
        # NEVER default is_cheap to True! Omitted -> None (explicit unknown cost classification).
        is_cheap = _strict_opt_bool(clean_payload.get("is_cheap"), "is_cheap")
        clean_payload["is_cheap"] = is_cheap

        spec_obj = clean_payload.get("test_spec")
        if spec_obj is not None:
            derived_id, def_sha256 = canonical_content_id("fchk", spec_obj, strip_ephemeral=True)
            if not content_id and not clean_payload.get("check_test_id"):
                content_id = derived_id
        if not content_id and clean_payload.get("check_test_id"):
            content_id = str(clean_payload["check_test_id"]).strip()
        clean_payload["check_test_id"] = content_id
        clean_payload["attempt_id"] = attempt_id

    elif kind == "experiment":
        ak = str(clean_payload.get("attempt_kind") or "unknown").strip().lower()
        if ak not in EXPERIMENT_ATTEMPT_KINDS:
            raise ValueError(f"attempt_kind must be one of {EXPERIMENT_ATTEMPT_KINDS}")
        clean_payload["attempt_kind"] = ak
        # Strict JSON boolean validation: reject "false"/"0"/1 fail-closed!
        ind_ver = _strict_opt_bool(clean_payload.get("independently_verified"), "independently_verified")
        clean_payload["independently_verified"] = bool(ind_ver) if ind_ver is not None else False
        clean_payload["verifier_id"] = str(clean_payload.get("verifier_id") or "").strip()
        clean_payload["producer_id"] = str(clean_payload.get("producer_id") or clean_payload.get("author_id") or actor or "").strip()
        clean_payload["verification_ref"] = str(clean_payload.get("verification_ref") or "").strip()

        exp_id = str(content_id or clean_payload.get("experiment_id") or "").strip()
        content_id = exp_id
        clean_payload["experiment_id"] = exp_id
        if clean_payload.get("metric_value") is not None:
            clean_payload["metric_value_str"] = _norm_num_str(clean_payload["metric_value"])
        else:
            clean_payload["metric_value_str"] = ""
        clean_payload["completed_at"] = str(clean_payload.get("completed_at") or observed_at or "").strip()
        if clean_payload["completed_at"] and epoch(clean_payload["completed_at"]) is None:
            raise ValueError("completed_at must be valid ISO-8601 timestamp")

    elif kind == "round_freeze":
        if not round_id:
            raise ValueError("round_id is required to freeze a round")
        content_id = round_id
        observed_at = observed_at or now()
        adj_at = str(clean_payload.get("adjudicated_at") or "").strip()
        if adj_at:
            if epoch(adj_at) is None:
                raise ValueError("adjudicated_at must be valid ISO-8601 timestamp")
            if epoch(adj_at) < epoch(observed_at):
                raise ValueError("adjudicated_at cannot precede round_frozen_at")
        clean_payload["frozen_at"] = observed_at
        clean_payload["adjudicated_at"] = adj_at

    elif kind == "retract":
        target_id = str(content_id or clean_payload.get("target_event_id") or "").strip()
        if not target_id:
            raise ValueError("target_event_id is required for retract event")
        content_id = target_id
        clean_payload["target_event_id"] = target_id
        clean_payload["reason"] = str(clean_payload.get("reason") or "retracted").strip()[:400]
        observed_at = observed_at or now()

    ev_id = new_id("sopev")
    ts = now()
    with store.tx():
        if kind == "retract":
            orig = store.one(
                "SELECT id, kind FROM sop_metric_events WHERE id=? AND project=? AND division=?",
                (content_id, project, division),
            )
            if not orig:
                raise LookupError(f"target event {content_id!r} not found in {project}/{division}")
            if orig["kind"] == "retract":
                raise ValueError("cannot retract a retract event")

        # Guard A: Post-freeze candidate_path protection!
        if kind == "candidate_path" and round_id:
            fr_info = _active_frozen_round_info(store, project, division, round_id)
            if fr_info and fr_info.get("frozen_at"):
                rec_ep = epoch(clean_payload.get("recorded_at") or observed_at) or 0.0
                fr_ep = epoch(fr_info["frozen_at"]) or 0.0
                if rec_ep > fr_ep and not clean_payload.get("is_correction"):
                    raise ValueError(
                        f"round {round_id!r} is already frozen at {fr_info['frozen_at']}; "
                        f"post-freeze candidate_path ({clean_payload.get('recorded_at')}) refused without explicit is_correction=true + correction_ref"
                    )

        # Guard B: Idempotent ingest on falsification_check attempt_id!
        if kind == "falsification_check" and attempt_id:
            existing_att = store.one(
                "SELECT * FROM sop_metric_events WHERE project=? AND division=? AND kind='falsification_check' AND attempt_id=? LIMIT 1",
                (project, division, attempt_id),
            )
            if existing_att:
                if existing_att["content_id"] != content_id or (
                    def_sha256 and existing_att["def_sha256"] and existing_att["def_sha256"] != def_sha256
                ):
                    raise ValueError(
                        f"attempt_id collision on {attempt_id!r}: conflicting check_test_id/definition "
                        f"(existing={existing_att['content_id']}, incoming={content_id})"
                    )
                return _event_view(existing_att, idempotent=True)

        # Guard C: Content-ID collision rejection (same content_id with conflicting canonical definition)!
        if kind in ("candidate_path", "falsification_check") and content_id and def_sha256:
            prior_defs = store.q(
                "SELECT id, def_sha256 FROM sop_metric_events "
                "WHERE project=? AND division=? AND kind=? AND content_id=? AND def_sha256 != ''",
                (project, division, kind, content_id),
            )
            if prior_defs:
                retracted_set = {
                    (r["content_id"] or "").strip()
                    for r in store.q(
                        "SELECT content_id FROM sop_metric_events WHERE project=? AND division=? AND kind='retract'",
                        (project, division),
                    )
                }
                for pd in prior_defs:
                    if pd["id"] not in retracted_set and pd["def_sha256"] != def_sha256:
                        raise ValueError(
                            f"content_id collision on {kind} {content_id!r}: conflicting canonical definition "
                            f"(existing={pd['def_sha256'][:12]}, incoming={def_sha256[:12]})"
                        )

        prev = store.one(
            "SELECT event_sha256 FROM sop_metric_events WHERE project=? AND division=? ORDER BY seq DESC LIMIT 1",
            (project, division),
        )
        prev_sha = (prev or {}).get("event_sha256") or ("0" * 64)
        ev_hash = _sha256(_canon({
            "id": ev_id, "project": project, "division": division, "round_id": round_id,
            "kind": kind, "content_id": content_id, "attempt_id": attempt_id, "def_sha256": def_sha256,
            "payload": clean_payload, "observed_at": observed_at,
            "prev_event_sha256": prev_sha, "actor": actor,
        }))
        store.x(
            """INSERT INTO sop_metric_events(
                 id, project, division, round_id, kind, content_id, attempt_id, def_sha256,
                 payload_json, observed_at, prev_event_sha256, event_sha256, actor, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ev_id, project, division, round_id, kind, content_id, attempt_id, def_sha256,
             _canon(clean_payload), observed_at, prev_sha, ev_hash, actor, ts),
        )
        if kind == "round_freeze":
            srow = store.one("SELECT frozen_rounds_json FROM sop_metric_scopes WHERE project=? AND division=?", (project, division))
            frounds = _json_loads((srow or {}).get("frozen_rounds_json"), {})
            frounds[round_id] = {"frozen_at": observed_at, "adjudicated_at": clean_payload.get("adjudicated_at") or ""}
            if srow:
                store.x(
                    "UPDATE sop_metric_scopes SET frozen_rounds_json=?, updated_at=? WHERE project=? AND division=?",
                    (json.dumps(frounds, sort_keys=True), ts, project, division),
                )
            else:
                store.x(
                    "INSERT INTO sop_metric_scopes(project, division, frozen_rounds_json, updated_at, actor) VALUES(?,?,?,?,?)",
                    (project, division, json.dumps(frounds, sort_keys=True), ts, actor),
                )
        row = store.one("SELECT * FROM sop_metric_events WHERE id=?", (ev_id,))
    return _event_view(row)


# ---------- Pure Deterministic Replay Engine (Exact Fraction Math) ----------

def _pct_improvement_exact(baseline_fr, val_fr, direction):
    """Exact rational Fraction percentage improvement over baseline_fr (zero float rounding drift!)."""
    if baseline_fr is None or val_fr is None or baseline_fr == 0:
        return None
    denom = abs(baseline_fr)
    if direction == "min":
        return ((baseline_fr - val_fr) * Fraction(100)) / denom
    return ((val_fr - baseline_fr) * Fraction(100)) / denom


def _norm_freeze_entry(val):
    if isinstance(val, dict):
        return {"frozen_at": str(val.get("frozen_at") or ""), "adjudicated_at": str(val.get("adjudicated_at") or "")}
    return {"frozen_at": str(val or ""), "adjudicated_at": ""}


def replay_metrics(scope, events):
    """Pure deterministic replay of all 3 SOP metrics strictly from `(scope, events)`."""
    chain_ok = True
    prev_expected = "0" * 64
    retracted_ids = set()
    retract_audit = []
    parsed_events = []

    ordered = sorted(events, key=lambda e: int(e["seq"]))
    for e in ordered:
        payload = e["payload"] if isinstance(e.get("payload"), dict) else _json_loads(e.get("payload_json"), {})
        if e.get("prev_event_sha256") != prev_expected:
            chain_ok = False
        recomputed = _sha256(_canon({
            "id": e["id"], "project": e["project"], "division": e["division"],
            "round_id": e.get("round_id") or "", "kind": e["kind"],
            "content_id": e.get("content_id") or "",
            "attempt_id": e.get("attempt_id") or "",
            "def_sha256": e.get("def_sha256") or "",
            "payload": payload, "observed_at": e.get("observed_at") or "",
            "prev_event_sha256": e.get("prev_event_sha256") or "", "actor": e.get("actor") or "owner",
        }))
        if recomputed != e.get("event_sha256"):
            chain_ok = False
        prev_expected = e.get("event_sha256") or prev_expected
        pe = {**e, "payload": payload}
        parsed_events.append(pe)
        if e["kind"] == "retract":
            tid = str(e.get("content_id") or payload.get("target_event_id") or "").strip()
            if tid:
                retracted_ids.add(tid)
                retract_audit.append({
                    "retract_event_id": e["id"], "target_event_id": tid,
                    "reason": payload.get("reason") or "", "seq": int(e["seq"]),
                })

    active_events = [e for e in parsed_events if e["kind"] != "retract" and e["id"] not in retracted_ids]

    # Resolve frozen rounds purely from non-retracted round_freeze events
    retracted_freeze_rounds = {
        (e.get("round_id") or "").strip()
        for e in parsed_events
        if e["kind"] == "round_freeze" and e["id"] in retracted_ids
    }
    frozen_rounds = {
        rid: _norm_freeze_entry(v)
        for rid, v in (scope.get("frozen_rounds") or {}).items()
        if rid not in retracted_freeze_rounds
    }
    for e in active_events:
        if e["kind"] == "round_freeze" and e.get("round_id"):
            frozen_rounds[e["round_id"]] = {
                "frozen_at": e.get("observed_at") or e["payload"].get("frozen_at") or "",
                "adjudicated_at": e["payload"].get("adjudicated_at") or "",
            }

    # ---------- Metric 1: Candidate paths per round (strict pre-freeze <= frozen_at <= adjudicated_at) ----------
    frozen_complete_by_round = {}
    frozen_partial_by_round = {}
    post_freeze_excluded_by_round = {}
    post_freeze_corrections_by_round = {}
    unfrozen_complete_by_round = {}
    path_missing_id_events = []
    path_collisions = []
    path_def_seen = {}

    for e in active_events:
        if e["kind"] != "candidate_path":
            continue
        p = e["payload"]
        rid = (e.get("round_id") or "").strip()
        cid = (e.get("content_id") or p.get("path_content_id") or "").strip()
        st = (p.get("status") or "unknown").strip().lower()
        dsha = (e.get("def_sha256") or "").strip()
        if not rid or not cid or st == "unknown":
            path_missing_id_events.append({
                "event_id": e["id"],
                "missing": [k for k, ok in (("round_id", bool(rid)), ("path_content_id", bool(cid)), ("status", st != "unknown")) if not ok],
            })
            continue
        if dsha:
            if cid in path_def_seen and path_def_seen[cid] != dsha:
                path_collisions.append({"event_id": e["id"], "content_id": cid})
                continue
            path_def_seen[cid] = dsha

        if rid in frozen_rounds:
            fr = frozen_rounds[rid]
            fr_ep = epoch(fr["frozen_at"]) if fr["frozen_at"] else None
            adj_ep = epoch(fr["adjudicated_at"]) if fr["adjudicated_at"] else None
            rec_at = p.get("recorded_at") or e.get("observed_at") or e.get("created_at") or ""
            rec_ep = epoch(rec_at) if rec_at else None
            is_corr = (p.get("is_correction") is True) and bool(str(p.get("correction_ref") or "").strip())

            # Enforce ordering: recorded_at <= frozen_at <= adjudicated_at
            order_bad = False
            if adj_ep is not None and fr_ep is not None and adj_ep < fr_ep:
                order_bad = True
            if fr_ep is not None and (rec_ep is None or rec_ep > fr_ep):
                if is_corr and st == "complete":
                    post_freeze_corrections_by_round.setdefault(rid, set()).add(cid)
                else:
                    post_freeze_excluded_by_round.setdefault(rid, []).append({
                        "event_id": e["id"], "content_id": cid, "recorded_at": rec_at, "frozen_at": fr["frozen_at"],
                    })
                continue
            if order_bad:
                post_freeze_excluded_by_round.setdefault(rid, []).append({
                    "event_id": e["id"], "content_id": cid, "reason": "adjudicated_before_freeze",
                })
                continue

            if st == "complete":
                frozen_complete_by_round.setdefault(rid, set()).add(cid)
            else:
                frozen_partial_by_round.setdefault(rid, set()).add(cid)
        else:
            if st == "complete":
                unfrozen_complete_by_round.setdefault(rid, set()).add(cid)

    per_frozen_round = {}
    for rid in sorted(frozen_rounds.keys()):
        fr = frozen_rounds[rid]
        comp_ids = sorted(frozen_complete_by_round.get(rid, set()))
        corr_ids = sorted(post_freeze_corrections_by_round.get(rid, set()) - set(comp_ids))
        part_ids = sorted(frozen_partial_by_round.get(rid, set()))
        pf_excl = post_freeze_excluded_by_round.get(rid, [])
        per_frozen_round[rid] = {
            "frozen_at": fr["frozen_at"],
            "adjudicated_at": fr["adjudicated_at"],
            "unique_complete_paths": len(comp_ids),
            "complete_path_ids": comp_ids,
            "post_freeze_correction_paths": len(corr_ids),
            "post_freeze_correction_ids": corr_ids,
            "post_freeze_excluded": pf_excl,
            "unique_partial_paths_excluded": len(part_ids),
        }

    if not frozen_rounds and not path_missing_id_events and not unfrozen_complete_by_round:
        paths_status = "unknown"
    elif not frozen_rounds:
        paths_status = "unknown_no_frozen_rounds"
    elif path_missing_id_events or path_collisions:
        paths_status = "measured_with_unknown_events"
    else:
        paths_status = "measured"

    candidate_paths_metric = {
        "status": paths_status,
        "frozen_round_count": len(frozen_rounds),
        "per_frozen_round": per_frozen_round,
        "total_unique_complete_paths_across_frozen_rounds": sum(v["unique_complete_paths"] for v in per_frozen_round.values()),
        "unfrozen_rounds_excluded": {rid: len(s) for rid, s in sorted(unfrozen_complete_by_round.items())},
        "content_id_collisions": path_collisions,
        "unknown_or_unlinked_events": path_missing_id_events,
    }

    # ---------- Metric 2: Cheap falsification checks across rounds (strict bool is_cheap + attempt_id idempotency!) ----------
    unique_cheap_tests = set()
    cheap_attempts_total = 0
    cheap_by_round = {}
    non_cheap_attempts = 0
    unknown_cost_class_events = []
    falsify_missing_id_events = []
    falsify_collisions = []
    falsify_def_seen = {}
    seen_attempt_ids = set()
    duplicate_attempt_ingests_ignored = 0

    for e in active_events:
        if e["kind"] != "falsification_check":
            continue
        p = e["payload"]
        cid = (e.get("content_id") or p.get("check_test_id") or "").strip()
        rid = (e.get("round_id") or "").strip()
        att_id = (e.get("attempt_id") or p.get("attempt_id") or "").strip()
        dsha = (e.get("def_sha256") or "").strip()
        if not cid or not rid:
            falsify_missing_id_events.append({
                "event_id": e["id"],
                "missing": [k for k, ok in (("check_test_id", bool(cid)), ("round_id", bool(rid))) if not ok],
            })
            continue
        if dsha:
            if cid in falsify_def_seen and falsify_def_seen[cid] != dsha:
                falsify_collisions.append({"event_id": e["id"], "check_test_id": cid})
                continue
            falsify_def_seen[cid] = dsha
        # Idempotent dedupe by attempt_id so duplicate ingest NEVER inflates attempts/reuses!
        if att_id:
            if att_id in seen_attempt_ids:
                duplicate_attempt_ingests_ignored += 1
                continue
            seen_attempt_ids.add(att_id)

        raw_cheap = p.get("is_cheap")
        if not isinstance(raw_cheap, bool):
            # Missing or non-bool cost classification -> explicit unknown, EXCLUDED from cheap counts!
            unknown_cost_class_events.append({"event_id": e["id"], "check_test_id": cid, "round_id": rid})
            continue
        if raw_cheap is False:
            non_cheap_attempts += 1
            continue

        cheap_attempts_total += 1
        unique_cheap_tests.add(cid)
        rrec = cheap_by_round.setdefault(rid, {"unique_ids": set(), "attempts": 0})
        rrec["unique_ids"].add(cid)
        rrec["attempts"] += 1

    if cheap_attempts_total == 0:
        falsify_status = "unknown"
    elif falsify_missing_id_events or unknown_cost_class_events or falsify_collisions:
        falsify_status = "measured_with_unknown_events"
    else:
        falsify_status = "measured"

    falsification_metric = {
        "status": falsify_status,
        "unique_cheap_test_ids_count": len(unique_cheap_tests) if cheap_attempts_total > 0 else None,
        "unique_cheap_test_ids": sorted(unique_cheap_tests),
        "total_cheap_attempts": cheap_attempts_total if cheap_attempts_total > 0 else None,
        "repeat_or_reuse_count": (cheap_attempts_total - len(unique_cheap_tests)) if cheap_attempts_total > 0 else None,
        "non_cheap_attempts_excluded": non_cheap_attempts,
        "unknown_cost_class_events": unknown_cost_class_events,
        "duplicate_attempt_ingests_ignored": duplicate_attempt_ingests_ignored,
        "content_id_collisions": falsify_collisions,
        "per_round": {
            rid: {
                "unique_test_ids": len(v["unique_ids"]),
                "attempts": v["attempts"],
                "repeat_or_reuse_count": v["attempts"] - len(v["unique_ids"]),
            }
            for rid, v in sorted(cheap_by_round.items())
        },
        "unknown_or_unlinked_events": falsify_missing_id_events,
    }

    # ---------- Metric 3: Total experiments before first eligible threshold winner (exact Fraction!) ----------
    thr_fr = _opt_fraction(scope.get("win_threshold_pct") if scope.get("win_threshold_pct") not in (None, "") else "1.0")
    base_fr = _opt_fraction(scope.get("baseline_value"))
    base_ref_req = (scope.get("baseline_ref") or "").strip()
    unit_req = (scope.get("metric_unit") or "").strip()
    dir_req = (scope.get("metric_direction") or "").strip().lower()

    scope_missing = []
    if base_fr is None or base_fr == 0:
        scope_missing.append("nonzero_baseline_value")
    if not unit_req:
        scope_missing.append("metric_unit")
    if dir_req not in METRIC_DIRECTIONS:
        scope_missing.append("metric_direction")

    completed_by_exp = {}
    failed_events = []
    retry_events = []
    aborted_events = []
    exp_unknown_events = []
    eligible_winners = []
    unverified_or_invalid_verifier_hits = []

    for e in active_events:
        if e["kind"] != "experiment":
            continue
        p = e["payload"]
        exp_id = (e.get("content_id") or p.get("experiment_id") or "").strip()
        ak = (p.get("attempt_kind") or "unknown").strip().lower()
        comp_at = (p.get("completed_at") or e.get("observed_at") or "").strip()
        comp_ep = epoch(comp_at) if comp_at else None

        if not exp_id or ak == "unknown":
            exp_unknown_events.append({
                "event_id": e["id"],
                "missing": [k for k, ok in (("experiment_id", bool(exp_id)), ("attempt_kind", ak != "unknown")) if not ok],
            })
            continue
        if ak == "failed":
            failed_events.append({"event_id": e["id"], "experiment_id": exp_id, "seq": int(e["seq"]), "at": comp_at})
            continue
        if ak == "retry":
            retry_events.append({"event_id": e["id"], "experiment_id": exp_id, "seq": int(e["seq"]), "at": comp_at})
            continue
        if ak == "aborted":
            aborted_events.append({"event_id": e["id"], "experiment_id": exp_id, "seq": int(e["seq"]), "at": comp_at})
            continue

        if comp_ep is None:
            exp_unknown_events.append({"event_id": e["id"], "experiment_id": exp_id, "missing": ["completed_at"]})
            continue

        sort_key = (comp_ep, int(e["seq"]), exp_id)
        val_raw = p.get("metric_value_str") if p.get("metric_value_str") else p.get("metric_value")
        val_fr = _opt_fraction(val_raw)
        e_unit = str(p.get("metric_unit") or "").strip()
        e_bref = str(p.get("baseline_ref") or "").strip()
        # Strict JSON bool check on replay too!
        ver = (p.get("independently_verified") is True)
        vref = str(p.get("verification_ref") or "").strip()
        vid = str(p.get("verifier_id") or "").strip()
        pid_prod = str(p.get("producer_id") or p.get("author_id") or e.get("actor") or "").strip()
        distinct_verifier = bool(vid and pid_prod and vid.lower() != pid_prod.lower())

        rec = {
            "event_id": e["id"],
            "experiment_id": exp_id,
            "seq": int(e["seq"]),
            "completed_at": comp_at,
            "sort_key": sort_key,
            "metric_value": float(val_fr) if val_fr is not None else None,
            "metric_value_exact": str(val_fr) if val_fr is not None else "",
            "metric_unit": e_unit,
            "independently_verified": ver,
            "verifier_id": vid,
            "producer_id": pid_prod,
            "verification_ref": vref,
        }
        if exp_id not in completed_by_exp or sort_key < completed_by_exp[exp_id]["sort_key"]:
            completed_by_exp[exp_id] = rec

        if not scope_missing and val_fr is not None and e_unit.lower() == unit_req.lower():
            if base_ref_req and e_bref != base_ref_req:
                continue
            pct_fr = _pct_improvement_exact(base_fr, val_fr, dir_req)
            if pct_fr is not None and pct_fr >= thr_fr:
                win_rec = {**rec, "pct_improvement": round(float(pct_fr), 6), "pct_improvement_exact": f"{pct_fr.numerator}/{pct_fr.denominator}"}
                if ver and vref and distinct_verifier:
                    eligible_winners.append(win_rec)
                else:
                    why = []
                    if not ver:
                        why.append("independently_verified_false")
                    if not vref:
                        why.append("missing_verification_ref")
                    if not vid:
                        why.append("missing_verifier_id")
                    elif vid.lower() == pid_prod.lower():
                        why.append("verifier_equals_producer")
                    unverified_or_invalid_verifier_hits.append({
                        "event_id": e["id"], "experiment_id": exp_id, "reasons": why,
                    })

    ordered_completed = sorted(completed_by_exp.values(), key=lambda x: x["sort_key"])
    eligible_winners.sort(key=lambda x: x["sort_key"])

    if scope_missing:
        exp_status = "unknown"
        winner_status = "unknown_incomplete_scope"
        first_winner = None
        before_count = None
        including_count = None
        failed_before = None
        retries_before = None
    elif not eligible_winners:
        exp_status = "unknown_until_verified_win"
        winner_status = "none_verified_yet"
        first_winner = None
        before_count = None
        including_count = None
        failed_before = None
        retries_before = None
    else:
        fw = eligible_winners[0]
        cutoff = fw["sort_key"]
        before_list = [x for x in ordered_completed if x["sort_key"] < cutoff and x["experiment_id"] != fw["experiment_id"]]
        incl_list = [x for x in ordered_completed if x["sort_key"] <= cutoff or x["experiment_id"] == fw["experiment_id"]]
        failed_before = sum(1 for x in failed_events if (epoch(x["at"]) or float("inf"), x["seq"], x["experiment_id"]) < cutoff)
        retries_before = sum(1 for x in retry_events if (epoch(x["at"]) or float("inf"), x["seq"], x["experiment_id"]) < cutoff)
        first_winner = {
            "event_id": fw["event_id"],
            "experiment_id": fw["experiment_id"],
            "seq": fw["seq"],
            "completed_at": fw["completed_at"],
            "metric_value": fw["metric_value"],
            "metric_unit": fw["metric_unit"],
            "pct_improvement": fw["pct_improvement"],
            "pct_improvement_exact": fw["pct_improvement_exact"],
            "verifier_id": fw["verifier_id"],
            "producer_id": fw["producer_id"],
            "verification_ref": fw["verification_ref"],
        }
        before_count = len(before_list)
        including_count = len(incl_list)
        winner_status = "verified_winner_found"
        exp_status = "measured_with_unknown_events" if exp_unknown_events else "measured"

    experiments_metric = {
        "status": exp_status,
        "winner_status": winner_status,
        "win_threshold_pct": float(thr_fr) if thr_fr is not None else 1.0,
        "baseline_value": float(base_fr) if base_fr is not None else None,
        "baseline_ref": base_ref_req,
        "metric_unit": unit_req,
        "metric_direction": dir_req,
        "scope_missing_fields": scope_missing,
        "first_verified_winner": first_winner,
        "experiments_before_first_win": before_count,
        "experiments_including_first_win": including_count,
        "completed_distinct_experiments_total": len(ordered_completed),
        "failed_attempts_before_first_win": failed_before,
        "retry_attempts_before_first_win": retries_before,
        "failed_attempts_total": len(failed_events),
        "retry_attempts_total": len(retry_events),
        "aborted_attempts_total": len(aborted_events),
        "unverified_or_invalid_verifier_hits_ignored": unverified_or_invalid_verifier_hits,
        "remaining_verified_winners_count": len(eligible_winners),
        "unknown_or_unlinked_events": exp_unknown_events,
    }

    report_body = {
        "schema": SCHEMA_VERSION,
        "project": scope["project"],
        "division": scope["division"],
        "ledger": {
            "total_events": len(parsed_events),
            "active_events": len(active_events),
            "retracted_events": len(retracted_ids),
            "retractions": retract_audit,
            "hash_chain_ok": chain_ok,
            "head_event_sha256": prev_expected if parsed_events else "",
        },
        "candidate_paths_per_round": candidate_paths_metric,
        "cheap_falsification_checks": falsification_metric,
        "experiments_to_first_win": experiments_metric,
        "boundaries": dict(BOUNDARIES),
    }
    report_body["replay_sha256"] = _sha256(_canon(report_body))
    return report_body


def division_report(store, project, division):
    """Replay SOP metrics deterministically for `(project, division)` directly from the append-only ledger."""
    ensure_schema(store)
    scope = get_scope(store, project, division)
    events = store.q(
        "SELECT * FROM sop_metric_events WHERE project=? AND division=? ORDER BY seq ASC",
        (project, division),
    )
    return replay_metrics(scope, events)


def status_view(store, project, *, division=None):
    """Read-only SOP metrics overview across one or all tracked divisions in `project`."""
    ensure_schema(store)
    if division:
        divs = [division]
    else:
        s_divs = {r["division"] for r in store.q("SELECT division FROM sop_metric_scopes WHERE project=?", (project,))}
        e_divs = {r["division"] for r in store.q("SELECT DISTINCT division FROM sop_metric_events WHERE project=?", (project,))}
        divs = sorted(s_divs | e_divs)
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "event_contract": dict(EVENT_CONTRACT),
        "boundaries": dict(BOUNDARIES),
        "division_count": len(divs),
        "divisions": {d: division_report(store, project, d) for d in divs},
    }
