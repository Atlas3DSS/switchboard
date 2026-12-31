"""Opt-in Per-Seat Shape Radio & Owner-Asleep Hard-Thinking Mode (`sb_shape_radio_v1`).

Deterministic, strictly default-OFF, review/nudge-only layer meter hooked onto Switchboard's
existing `league.tick()` loop (zero new timers, zero auto-promotion, zero auto-spend, zero
paid expansion, zero unblinding or modification of `blind_review_v1`):

1. Strict Adjacent Matched-Series Pairing (ZERO first-vs-last confounding across unrelated runs):
   - Within-series detectors (`cost_vs_error_divergence`, `recovery_shape_shift`) pair ONLY
     adjacent chronological steps `s[i-1] -> s[i]` inside an identical
     `(series_id, source_id, window_id, phase_id, units, metric_direction)` series.
   - Cross-arm detectors (`rank_reversal`) compare ONLY matched chronological observations within
     an identical `(window_id, phase_id, units, metric_direction)` cohort (never cross-unit or
     cross-window).
   - Cross-seam detector (`seam_drift`) compares ONLY adjacent window/phase transitions inside an
     identical `(series_id, source_id, units, metric_direction)` series.
2. Separate Materiality Floors Per Metric Family / Unit:
   - Never shares one raw `1.0` floor across bytes vs error rates; resolves
     `family:unit -> unit -> family -> default` cleanly.
3. Dynamic 3-Floor Seat Routing via `switchboard/nodes.py` (`basement`, `middle`, `lead`):
   - Zero hardcoded agent names; NEVER wakes idle, paused, stopped, or stood-down seats outside
     explicitly opted-in live `active_nudge_seats`.
4. Explicit Separation of Durable `meter_state` vs Active `nudge_state`, Local Bounded Evidence
   Records (`units`, `series_id`, `window_id`, `phase_id`, `source_id`, `observed_at`,
   `metric_direction`, distinct `pending` vs `measured_zero` vs `unknown`, resolution/retraction,
   and `later_outcome` linkage), and Opt-In DST-Aware Nightly Sleep Mode (`ZoneInfo`, e.g.
   `23:45-07:00 America/Los_Angeles`) with automatic daytime revert and Wake-Up Brief preserving
   raw observation IDs & timestamps separately.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import hosts, nodes
from .store import epoch, iso_from_epoch, new_id, now

SCHEMA_VERSION = "sb_shape_radio_v1"
SEAT_LAYERS = ("basement", "middle", "lead")
SHAPE_KINDS = (
    # Lower / measurement (basement)
    "cost_vs_error_divergence",
    "recovery_shape_shift",
    # Middle / audit (middle)
    "proxy_vs_outcome_disagreement",
    "correlated_multi_arm_failure",
    "seam_drift",
    # Top / PM (lead)
    "rank_reversal",
    "budget_or_threshold_crossing",
    "unresolved_cross_layer_tradeoff",
)
SHAPE_TO_SEAT = {
    "cost_vs_error_divergence": "basement",
    "recovery_shape_shift": "basement",
    "proxy_vs_outcome_disagreement": "middle",
    "correlated_multi_arm_failure": "middle",
    "seam_drift": "middle",
    "rank_reversal": "lead",
    "budget_or_threshold_crossing": "lead",
    "unresolved_cross_layer_tradeoff": "lead",
}
OBSERVATION_STATUSES = ("measured", "measured_zero", "pending", "unknown", "invalid")
RESOLUTION_STATUSES = ("ACTIVE", "RESOLVED", "RETRACTED")
NUDGE_STATUSES = ("OPEN", "ACKED", "DEFERRED", "RESOLVED", "RETRACTED", "EXPIRED")
SLEEP_STATES = ("ACTIVE", "REVERTED_DAYTIME", "HALTED_PAUSED", "MANUALLY_ENDED")
METRIC_DIRECTIONS = ("min", "max")
WINDOW_RX = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_SLEEP_TZ = "America/Los_Angeles"

# Separate materiality floors per metric family/unit (NEVER share one raw 1.0 across bytes and error rates!)
DEFAULT_MATERIAL_FLOORS = {
    "primary": 1.0,
    "cost_or_size": 1.0,
    "error_value": 0.001,
    "proxy_delta": 1.0,
    "outcome_delta": 1.0,
    "recovery_delta": 0.05,
    "seam_delta": 1.0,
    "bytes": 1.0,
    "bpt": 0.001,
    "error_rate": 0.001,
    "rate": 0.001,
    "pct": 0.1,
}

PAIRING_SCHEMA = {
    "schema": SCHEMA_VERSION,
    "within_series_key": ["series_id", "source_id", "window_id", "phase_id", "units", "metric_direction"],
    "within_series_comparison": "adjacent_matched_steps_only (s[i-1] -> s[i]; never first-vs-last)",
    "cross_arm_cohort_key": ["window_id", "phase_id", "units", "metric_direction"],
    "cross_seam_key": ["series_id", "source_id", "units", "metric_direction"],
    "cross_source_pairing_allowed": False,
    "mixed_unit_pairing_allowed": False,
    "distinct_observation_statuses": list(OBSERVATION_STATUSES),
    "explicit_metric_directions": list(METRIC_DIRECTIONS),
    "floor_resolution_order": ["<family>:<unit>", "<unit>", "<family>", "DEFAULT_MATERIAL_FLOORS[family]"],
    "meter_vs_nudge_separation": "durable shape_radio_meters (meter_state) strictly distinct from deduplicated shape_radio_nudges (nudge_state)",
}

DEFAULTS = {
    "enabled": False,
    "active_nudge_seats": [],          # Explicit opt-in live seats allowed to receive messages (never wakes idle seats!)
    "material_delta_floor": 1.0,       # Fallback primary floor; per-family/unit floors live in material_floors
    "material_floors": dict(DEFAULT_MATERIAL_FLOORS),
    "cooldown_minutes": 60.0,
    "max_open_nudges_per_seat": 3,
    "max_wakeup_brief_items": 5,
    "divisions": [],
    # Opt-in Owner-Asleep / Overnight Hard-Thinking Mode (strictly bounded local allowance, auto-reverts daytime)
    "sleep_mode_enabled": False,
    "sleep_nightly": False,
    "sleep_window_local": "",
    "sleep_tz": DEFAULT_SLEEP_TZ,
    "sleep_until_at": "",
    "auto_revert_daytime": True,
    "overnight_cooldown_scale": 0.5,
    "max_overnight_nudges": 6,
    "max_overnight_review_tokens": 200000,
    "max_overnight_local_jobs": 2,
    "paid_spend_allowed": False,       # Hard-locked False (zero paid expansion!)
}

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "default_enabled": False,
    "review_and_nudge_only": True,
    "auto_promote": False,
    "auto_launch": False,
    "auto_spend": False,
    "paid_expansion": False,
    "paid_spend_allowed": False,
    "veto": False,
    "wakes_idle_or_stood_down_seats": False,
    "unblinds_blind_review": False,
    "auto_enables_blind_review": False,
    "preserves_raw_obs_ids_and_timestamps": True,
    "distinct_pending_measured_zero_unknown": True,
    "adjacent_matched_series_only": True,
    "separate_per_unit_materiality_floors": True,
    "dst_aware_iana_zoneinfo": True,
    "automatic_daytime_revert": True,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS shape_radio_config (
  project TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  active_nudge_seats_json TEXT NOT NULL DEFAULT '[]',
  material_delta_floor REAL NOT NULL DEFAULT 1.0,
  material_floors_json TEXT NOT NULL DEFAULT '{}',
  cooldown_minutes REAL NOT NULL DEFAULT 60.0,
  max_open_nudges_per_seat INTEGER NOT NULL DEFAULT 3,
  max_wakeup_brief_items INTEGER NOT NULL DEFAULT 5,
  divisions_json TEXT NOT NULL DEFAULT '[]',
  sleep_mode_enabled INTEGER NOT NULL DEFAULT 0,
  sleep_nightly INTEGER NOT NULL DEFAULT 0,
  sleep_window_local TEXT NOT NULL DEFAULT '',
  sleep_tz TEXT NOT NULL DEFAULT 'America/Los_Angeles',
  sleep_until_at TEXT NOT NULL DEFAULT '',
  auto_revert_daytime INTEGER NOT NULL DEFAULT 1,
  overnight_cooldown_scale REAL NOT NULL DEFAULT 0.5,
  max_overnight_nudges INTEGER NOT NULL DEFAULT 6,
  max_overnight_review_tokens INTEGER NOT NULL DEFAULT 200000,
  max_overnight_local_jobs INTEGER NOT NULL DEFAULT 2,
  updated_at TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner'
);

CREATE TABLE IF NOT EXISTS shape_radio_evidence (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  series_id TEXT NOT NULL DEFAULT '',
  entry_id TEXT NOT NULL DEFAULT '',
  units TEXT NOT NULL,
  metric_direction TEXT NOT NULL DEFAULT 'min',
  window_id TEXT NOT NULL DEFAULT '',
  phase_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL DEFAULT '',
  observed_at TEXT NOT NULL,
  observation_status TEXT NOT NULL DEFAULT 'unknown',
  primary_value REAL,
  cost_or_size REAL,
  error_value REAL,
  proxy_delta REAL,
  outcome_delta REAL,
  recovery_delta REAL,
  seam_delta REAL,
  hard_fail INTEGER NOT NULL DEFAULT 0,
  receipt_sha256 TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  attest_id TEXT NOT NULL DEFAULT '',
  resolution_status TEXT NOT NULL DEFAULT 'ACTIVE',
  resolution_note TEXT NOT NULL DEFAULT '',
  resolved_at TEXT NOT NULL DEFAULT '',
  later_outcome_ref TEXT NOT NULL DEFAULT '',
  later_outcome_json TEXT NOT NULL DEFAULT '{}',
  later_outcome_at TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS shape_radio_evidence_proj_div
  ON shape_radio_evidence(project, division, resolution_status, observed_at);

CREATE TABLE IF NOT EXISTS shape_radio_meters (
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  seat TEXT NOT NULL,
  shape_kind TEXT NOT NULL,
  measurement_status TEXT NOT NULL DEFAULT 'unknown',
  signal_active INTEGER NOT NULL DEFAULT 0,
  measured_vs_unknown_json TEXT NOT NULL DEFAULT '{}',
  raw_observations_json TEXT NOT NULL DEFAULT '[]',
  summary TEXT NOT NULL DEFAULT '',
  smallest_discriminating_check TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (project, division, seat, shape_kind)
);

CREATE TABLE IF NOT EXISTS shape_radio_nudges (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  seat TEXT NOT NULL,
  shape_kind TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN',
  severity TEXT NOT NULL DEFAULT 'review',
  target_agent TEXT NOT NULL DEFAULT '',
  delivery_mode TEXT NOT NULL DEFAULT 'queued_meter_and_brief',
  woke_seat INTEGER NOT NULL DEFAULT 0,
  sleep_session_id TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL,
  smallest_discriminating_check TEXT NOT NULL,
  measured_vs_unknown_json TEXT NOT NULL DEFAULT '{}',
  raw_observations_json TEXT NOT NULL DEFAULT '[]',
  note TEXT NOT NULL DEFAULT '',
  later_outcome_ref TEXT NOT NULL DEFAULT '',
  later_outcome_json TEXT NOT NULL DEFAULT '{}',
  actor TEXT NOT NULL DEFAULT 'host',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, fingerprint)
);
CREATE INDEX IF NOT EXISTS shape_radio_nudges_proj_seat
  ON shape_radio_nudges(project, seat, status, created_at);

CREATE TABLE IF NOT EXISTS shape_radio_sleep_sessions (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  state TEXT NOT NULL,
  trigger_mode TEXT NOT NULL DEFAULT 'window',
  tz TEXT NOT NULL DEFAULT 'America/Los_Angeles',
  window_local TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  scheduled_revert_at TEXT NOT NULL DEFAULT '',
  reverted_at TEXT NOT NULL DEFAULT '',
  revert_reason TEXT NOT NULL DEFAULT '',
  nudges_emitted INTEGER NOT NULL DEFAULT 0,
  review_tokens_used INTEGER NOT NULL DEFAULT 0,
  local_jobs_used INTEGER NOT NULL DEFAULT 0,
  max_nudges INTEGER NOT NULL DEFAULT 6,
  max_review_tokens INTEGER NOT NULL DEFAULT 200000,
  max_local_jobs INTEGER NOT NULL DEFAULT 2,
  wakeup_brief_json TEXT NOT NULL DEFAULT '{}',
  raw_observation_ledger_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS shape_radio_sleep_proj_state
  ON shape_radio_sleep_sessions(project, state, started_at);

CREATE TABLE IF NOT EXISTS shape_radio_events (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '',
  seat TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS shape_radio_events_proj ON shape_radio_events(project, created_at);
"""


def _json_loads(s, default):
    if isinstance(s, (dict, list)):
        return s
    try:
        v = json.loads(s or "")
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _opt_float(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def ensure_schema(store):
    """Idempotently create Switchboard shape radio tables (and migrate additive columns cleanly)."""
    with store.lock:
        store.db.executescript(SCHEMA)
        ccols = {r[1] for r in store.db.execute("PRAGMA table_info(shape_radio_config)")}
        for col, decl in (("sleep_nightly", "INTEGER NOT NULL DEFAULT 0"),
                          ("sleep_tz", "TEXT NOT NULL DEFAULT 'America/Los_Angeles'"),
                          ("material_floors_json", "TEXT NOT NULL DEFAULT '{}'")):
            if col not in ccols:
                store.db.execute(f"ALTER TABLE shape_radio_config ADD COLUMN {col} {decl}")
        ecols = {r[1] for r in store.db.execute("PRAGMA table_info(shape_radio_evidence)")}
        for col, decl in (("series_id", "TEXT NOT NULL DEFAULT ''"),
                          ("metric_direction", "TEXT NOT NULL DEFAULT 'min'")):
            if col not in ecols:
                store.db.execute(f"ALTER TABLE shape_radio_evidence ADD COLUMN {col} {decl}")
        ncols = {r[1] for r in store.db.execute("PRAGMA table_info(shape_radio_nudges)")}
        for col, decl in (("later_outcome_ref", "TEXT NOT NULL DEFAULT ''"),
                          ("later_outcome_json", "TEXT NOT NULL DEFAULT '{}'")):
            if col not in ncols:
                store.db.execute(f"ALTER TABLE shape_radio_nudges ADD COLUMN {col} {decl}")
        scols = {r[1] for r in store.db.execute("PRAGMA table_info(shape_radio_sleep_sessions)")}
        for col, decl in (("tz", "TEXT NOT NULL DEFAULT 'America/Los_Angeles'"),
                          ("window_local", "TEXT NOT NULL DEFAULT ''")):
            if col not in scols:
                store.db.execute(f"ALTER TABLE shape_radio_sleep_sessions ADD COLUMN {col} {decl}")


def _log_event(store, project, kind, *, division="", seat="", detail=None, ts=None):
    store.x(
        "INSERT INTO shape_radio_events(id,project,division,seat,kind,detail_json,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (new_id("srev"), project, division or "", seat or "", kind,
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
    t = str(tz_name or DEFAULT_SLEEP_TZ).strip() or DEFAULT_SLEEP_TZ
    try:
        ZoneInfo(t)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ValueError(f"invalid IANA timezone {t!r}: {e}")
    return t


def floor_for(cfg, family, units=""):
    """Resolve separate materiality floor per metric family / unit (never share raw byte floor with error/recovery rates)."""
    floors = dict(DEFAULT_MATERIAL_FLOORS)
    custom_norm = {}
    custom = cfg.get("material_floors") if isinstance(cfg.get("material_floors"), dict) else {}
    for k, v in custom.items():
        fv = _opt_float(v)
        if fv is not None and fv > 0.0:
            kn = str(k).strip().lower()
            floors[kn] = fv
            custom_norm[kn] = fv
    fam = str(family or "primary").strip().lower()
    u = str(units or "").strip().lower()
    if u and f"{fam}:{u}" in floors:
        return floors[f"{fam}:{u}"]
    if fam in ("error_value", "recovery_delta"):
        return floors.get(fam, DEFAULT_MATERIAL_FLOORS[fam])
    if fam in custom_norm:
        return custom_norm[fam]
    if u and u in floors:
        return floors[u]
    if fam in floors:
        return floors[fam]
    fb = _opt_float(cfg.get("material_delta_floor"))
    return fb if (fb is not None and fb > 0.0) else 1.0


# ---------- Config & DST-Aware ZoneInfo Sleep Window Helpers ----------

def _cfg_view(row, project):
    if not row:
        c = dict(DEFAULTS)
        c["material_floors"] = dict(DEFAULT_MATERIAL_FLOORS)
        c["project"] = project
        c["configured"] = False
        c["updated_at"] = ""
        c["actor"] = ""
        return c
    merged_floors = dict(DEFAULT_MATERIAL_FLOORS)
    raw_fl = _json_loads(row["material_floors_json"] if "material_floors_json" in row.keys() else "{}", {})
    for k, v in raw_fl.items():
        fv = _opt_float(v)
        if fv is not None and fv > 0.0:
            merged_floors[str(k).strip().lower()] = fv
    return {
        "project": project,
        "configured": True,
        "enabled": bool(row["enabled"]),
        "active_nudge_seats": _json_loads(row["active_nudge_seats_json"], []),
        "material_delta_floor": float(row["material_delta_floor"]),
        "material_floors": merged_floors,
        "cooldown_minutes": float(row["cooldown_minutes"]),
        "max_open_nudges_per_seat": int(row["max_open_nudges_per_seat"]),
        "max_wakeup_brief_items": int(row["max_wakeup_brief_items"]),
        "divisions": _json_loads(row["divisions_json"], []),
        "sleep_mode_enabled": bool(row["sleep_mode_enabled"]),
        "sleep_nightly": bool(row["sleep_nightly"]) if "sleep_nightly" in row.keys() else False,
        "sleep_window_local": row["sleep_window_local"] or "",
        "sleep_tz": (row["sleep_tz"] if "sleep_tz" in row.keys() and row["sleep_tz"] else DEFAULT_SLEEP_TZ),
        "sleep_until_at": row["sleep_until_at"] or "",
        "auto_revert_daytime": bool(row["auto_revert_daytime"]),
        "overnight_cooldown_scale": float(row["overnight_cooldown_scale"]),
        "max_overnight_nudges": int(row["max_overnight_nudges"]),
        "max_overnight_review_tokens": int(row["max_overnight_review_tokens"]),
        "max_overnight_local_jobs": int(row["max_overnight_local_jobs"]),
        "paid_spend_allowed": False,
        "updated_at": row["updated_at"] or "",
        "actor": row["actor"] or "",
    }


def get_config(store, project):
    """Return project shape radio configuration (strictly default OFF when unconfigured)."""
    ensure_schema(store)
    row = store.one("SELECT * FROM shape_radio_config WHERE project=?", (project,))
    return _cfg_view(row, project)


def _norm_seat_list(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        raise ValueError("active_nudge_seats must be a list of seat roles (basement, middle, lead)")
    out = []
    for it in items:
        r = nodes.norm_role(it)
        if r not in out:
            out.append(r)
    return out


def set_config(store, project, body, *, actor="owner"):
    """Update project-scoped shape radio & sleep-mode config with fail-closed validation."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("config body must be a JSON object")
    if body.get("paid_spend_allowed") is True or body.get("paid_expansion") is True:
        raise ValueError("paid_spend_allowed / paid_expansion is forbidden on shape_radio (local bounded allowance only)")
    cur = get_config(store, project)

    enabled = bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else cur["enabled"]
    seats = _norm_seat_list(body["active_nudge_seats"]) if "active_nudge_seats" in body and body["active_nudge_seats"] is not None else list(cur["active_nudge_seats"])
    mat_floor = float(body["material_delta_floor"]) if body.get("material_delta_floor") is not None else cur["material_delta_floor"]
    if not (math.isfinite(mat_floor) and mat_floor > 0.0):
        raise ValueError("material_delta_floor must be finite and > 0")

    mat_floors = dict(cur["material_floors"])
    if body.get("material_floors") is not None:
        mf_in = body["material_floors"]
        if isinstance(mf_in, str):
            mf_in = json.loads(mf_in)
        if not isinstance(mf_in, dict):
            raise ValueError("material_floors must be a JSON object mapping family/unit -> positive float")
        for k, v in mf_in.items():
            fv = _opt_float(v)
            if fv is None or not (fv > 0.0):
                raise ValueError(f"material_floors[{k!r}] must be finite and > 0")
            mat_floors[str(k).strip().lower()] = fv

    cool_m = float(body["cooldown_minutes"]) if body.get("cooldown_minutes") is not None else cur["cooldown_minutes"]
    if not (1.0 <= cool_m <= 1440.0):
        raise ValueError("cooldown_minutes must be in [1, 1440]")
    max_open = int(body["max_open_nudges_per_seat"]) if body.get("max_open_nudges_per_seat") is not None else cur["max_open_nudges_per_seat"]
    if not (1 <= max_open <= 20):
        raise ValueError("max_open_nudges_per_seat must be in [1, 20]")
    max_brief = int(body["max_wakeup_brief_items"]) if body.get("max_wakeup_brief_items") is not None else cur["max_wakeup_brief_items"]
    if not (1 <= max_brief <= 12):
        raise ValueError("max_wakeup_brief_items must be in [1, 12]")

    divs = body.get("divisions")
    if divs is None:
        divs = list(cur["divisions"])
    elif isinstance(divs, str):
        divs = [d.strip() for d in divs.split(",") if d.strip()]
    elif isinstance(divs, list):
        divs = [str(d).strip() for d in divs if str(d).strip()]
    else:
        raise ValueError("divisions must be a list of division slugs")

    sleep_en = bool(body["sleep_mode_enabled"]) if "sleep_mode_enabled" in body and body["sleep_mode_enabled"] is not None else cur["sleep_mode_enabled"]
    sleep_nightly = bool(body["sleep_nightly"]) if "sleep_nightly" in body and body["sleep_nightly"] is not None else cur["sleep_nightly"]
    win = cur["sleep_window_local"] if "sleep_window_local" not in body or body["sleep_window_local"] is None else str(body["sleep_window_local"]).strip()
    if win and not WINDOW_RX.fullmatch(win):
        raise ValueError("sleep_window_local must be HH:MM-HH:MM (24h, e.g. 23:45-07:00) or empty")
    tz_name = _validate_tz(body["sleep_tz"]) if "sleep_tz" in body and body["sleep_tz"] is not None else _validate_tz(cur["sleep_tz"])
    if sleep_nightly and not win:
        raise ValueError("sleep_nightly requires an explicit sleep_window_local (e.g. 23:45-07:00)")
    until_at = cur["sleep_until_at"] if "sleep_until_at" not in body or body["sleep_until_at"] is None else str(body["sleep_until_at"]).strip()
    if until_at and epoch(until_at) is None:
        raise ValueError("sleep_until_at must be a valid ISO-8601 timestamp or empty")
    auto_rev = bool(body["auto_revert_daytime"]) if "auto_revert_daytime" in body and body["auto_revert_daytime"] is not None else cur["auto_revert_daytime"]
    if not auto_rev:
        raise ValueError("auto_revert_daytime cannot be disabled (overnight mode must revert automatically at daytime)")

    scale = float(body["overnight_cooldown_scale"]) if body.get("overnight_cooldown_scale") is not None else cur["overnight_cooldown_scale"]
    if not (0.25 <= scale <= 1.0):
        raise ValueError("overnight_cooldown_scale must be in [0.25, 1.0]")
    max_ov_nudges = int(body["max_overnight_nudges"]) if body.get("max_overnight_nudges") is not None else cur["max_overnight_nudges"]
    if not (1 <= max_ov_nudges <= 30):
        raise ValueError("max_overnight_nudges must be in [1, 30]")
    max_ov_toks = int(body["max_overnight_review_tokens"]) if body.get("max_overnight_review_tokens") is not None else cur["max_overnight_review_tokens"]
    if not (10000 <= max_ov_toks <= 2000000):
        raise ValueError("max_overnight_review_tokens must be in [10000, 2000000]")
    max_ov_jobs = int(body["max_overnight_local_jobs"]) if body.get("max_overnight_local_jobs") is not None else cur["max_overnight_local_jobs"]
    if not (0 <= max_ov_jobs <= 16):
        raise ValueError("max_overnight_local_jobs must be in [0, 16]")

    ts = now()
    with store.tx():
        store.x(
            """INSERT INTO shape_radio_config(
                 project, enabled, active_nudge_seats_json, material_delta_floor, material_floors_json,
                 cooldown_minutes, max_open_nudges_per_seat, max_wakeup_brief_items, divisions_json,
                 sleep_mode_enabled, sleep_nightly, sleep_window_local, sleep_tz, sleep_until_at,
                 auto_revert_daytime, overnight_cooldown_scale, max_overnight_nudges,
                 max_overnight_review_tokens, max_overnight_local_jobs, updated_at, actor
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project) DO UPDATE SET
                 enabled=excluded.enabled,
                 active_nudge_seats_json=excluded.active_nudge_seats_json,
                 material_delta_floor=excluded.material_delta_floor,
                 material_floors_json=excluded.material_floors_json,
                 cooldown_minutes=excluded.cooldown_minutes,
                 max_open_nudges_per_seat=excluded.max_open_nudges_per_seat,
                 max_wakeup_brief_items=excluded.max_wakeup_brief_items,
                 divisions_json=excluded.divisions_json,
                 sleep_mode_enabled=excluded.sleep_mode_enabled,
                 sleep_nightly=excluded.sleep_nightly,
                 sleep_window_local=excluded.sleep_window_local,
                 sleep_tz=excluded.sleep_tz,
                 sleep_until_at=excluded.sleep_until_at,
                 auto_revert_daytime=excluded.auto_revert_daytime,
                 overnight_cooldown_scale=excluded.overnight_cooldown_scale,
                 max_overnight_nudges=excluded.max_overnight_nudges,
                 max_overnight_review_tokens=excluded.max_overnight_review_tokens,
                 max_overnight_local_jobs=excluded.max_overnight_local_jobs,
                 updated_at=excluded.updated_at,
                 actor=excluded.actor""",
            (project, int(enabled), json.dumps(seats), mat_floor, json.dumps(mat_floors, sort_keys=True),
             cool_m, max_open, max_brief, json.dumps(divs), int(sleep_en), int(sleep_nightly), win, tz_name,
             until_at, int(auto_rev), scale, max_ov_nudges, max_ov_toks, max_ov_jobs, ts, actor),
        )
        _log_event(store, project, "config_set", detail={
            "enabled": enabled, "active_nudge_seats": seats, "sleep_mode_enabled": sleep_en,
            "sleep_nightly": sleep_nightly, "sleep_window_local": win, "sleep_tz": tz_name,
            "sleep_until_at": until_at, "actor": actor,
        }, ts=ts)
    return get_config(store, project)


def in_tz_sleep_window(window_str, tz_name, now_ep):
    """DST-aware IANA ZoneInfo check returning `(in_window: bool, revert_utc_ep: float | None)`."""
    if not window_str:
        return False, None
    m = WINDOW_RX.fullmatch(window_str.strip())
    if not m:
        return False, None
    tz = ZoneInfo(_validate_tz(tz_name))
    sh, sm, eh, em = (int(x) for x in m.groups())
    dt_local = datetime.fromtimestamp(float(now_ep), tz=timezone.utc).astimezone(tz)
    cur_min = dt_local.hour * 60 + dt_local.minute
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False, None
    if start_min < end_min:
        in_win = (start_min <= cur_min < end_min)
        if not in_win:
            return False, None
        end_date = dt_local.date()
    else:
        in_win = (cur_min >= start_min) or (cur_min < end_min)
        if not in_win:
            return False, None
        end_date = (dt_local.date() + timedelta(days=1)) if cur_min >= start_min else dt_local.date()
    end_local = datetime(end_date.year, end_date.month, end_date.day, eh, em, 0, tzinfo=tz)
    return True, end_local.astimezone(timezone.utc).timestamp()


# ---------- Local Bounded Evidence Records ----------

def _evidence_view(r):
    return {
        "id": r["id"],
        "project": r["project"],
        "division": r["division"],
        "series_id": r["series_id"] if "series_id" in r.keys() and r["series_id"] else r["entry_id"],
        "entry_id": r["entry_id"],
        "units": r["units"],
        "metric_direction": (r["metric_direction"] if "metric_direction" in r.keys() and r["metric_direction"] else "min"),
        "window_id": r["window_id"],
        "phase_id": r["phase_id"],
        "source_id": r["source_id"],
        "observed_at": r["observed_at"],
        "observation_status": r["observation_status"],
        "primary_value": r["primary_value"],
        "cost_or_size": r["cost_or_size"],
        "error_value": r["error_value"],
        "proxy_delta": r["proxy_delta"],
        "outcome_delta": r["outcome_delta"],
        "recovery_delta": r["recovery_delta"],
        "seam_delta": r["seam_delta"],
        "hard_fail": bool(r["hard_fail"]),
        "receipt_sha256": r["receipt_sha256"],
        "job_id": r["job_id"],
        "attest_id": r["attest_id"],
        "resolution_status": r["resolution_status"],
        "resolution_note": r["resolution_note"],
        "resolved_at": r["resolved_at"],
        "later_outcome_ref": r["later_outcome_ref"],
        "later_outcome": _json_loads(r["later_outcome_json"], {}),
        "later_outcome_at": r["later_outcome_at"],
        "actor": r["actor"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def add_evidence_record(store, project, body, *, actor="owner"):
    """Add one local bounded evidence record with explicit units, direction, series/window/phase/source IDs, and status."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("evidence body must be a JSON object")
    division = str(body.get("division") or "").strip()
    if not division:
        raise ValueError("division is required")
    units = str(body.get("units") or "").strip()
    if not units:
        raise ValueError("units is required on local bounded evidence records")
    mdir = str(body.get("metric_direction") or "").strip().lower()
    if not mdir:
        drow = store.one("SELECT direction FROM league_divisions WHERE project=? AND slug=?", (project, division))
        mdir = (drow["direction"] if (drow and drow.get("direction") in METRIC_DIRECTIONS) else "")
    if mdir not in METRIC_DIRECTIONS:
        raise ValueError(f"metric_direction must be explicitly 'min' or 'max' (got {mdir!r})")
    obs_status = str(body.get("observation_status") or "").strip().lower()
    if obs_status not in OBSERVATION_STATUSES:
        raise ValueError(f"observation_status must be one of {OBSERVATION_STATUSES}")
    observed_at = str(body.get("observed_at") or "").strip() or now()
    if epoch(observed_at) is None:
        raise ValueError("observed_at must be a valid ISO-8601 timestamp")

    pval = _opt_float(body.get("primary_value"))
    cost_v = _opt_float(body.get("cost_or_size"))
    err_v = _opt_float(body.get("error_value"))
    prox_v = _opt_float(body.get("proxy_delta"))
    out_v = _opt_float(body.get("outcome_delta"))
    rec_v = _opt_float(body.get("recovery_delta"))
    seam_v = _opt_float(body.get("seam_delta"))

    if obs_status == "measured_zero":
        if pval is None:
            pval = 0.0
        elif pval != 0.0:
            raise ValueError("observation_status='measured_zero' requires primary_value == 0.0")
    elif obs_status in ("pending", "unknown"):
        if pval is not None:
            raise ValueError(f"observation_status={obs_status!r} cannot carry numeric primary_value (use 'measured' or 'measured_zero')")

    ev_id = str(body.get("id") or "").strip() or new_id("srevd")
    entry_id = str(body.get("entry_id") or "").strip() or ev_id
    series_id = str(body.get("series_id") or "").strip() or entry_id
    window_id = str(body.get("window_id") or "").strip()
    phase_id = str(body.get("phase_id") or "").strip()
    source_id = str(body.get("source_id") or "").strip()
    rsha = str(body.get("receipt_sha256") or "").strip()
    jid = str(body.get("job_id") or "").strip()
    att = str(body.get("attest_id") or "").strip()
    hard_fail = bool(body.get("hard_fail"))
    lo_ref = str(body.get("later_outcome_ref") or "").strip()
    lo_obj = body.get("later_outcome") if isinstance(body.get("later_outcome"), dict) else {}
    lo_at = now() if (lo_ref or lo_obj) else ""

    ts = now()
    with store.tx():
        store.x(
            """INSERT INTO shape_radio_evidence(
                 id, project, division, series_id, entry_id, units, metric_direction,
                 window_id, phase_id, source_id, observed_at, observation_status,
                 primary_value, cost_or_size, error_value, proxy_delta, outcome_delta,
                 recovery_delta, seam_delta, hard_fail, receipt_sha256, job_id, attest_id,
                 resolution_status, resolution_note, resolved_at,
                 later_outcome_ref, later_outcome_json, later_outcome_at, actor, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ev_id, project, division, series_id, entry_id, units, mdir,
             window_id, phase_id, source_id, observed_at, obs_status,
             pval, cost_v, err_v, prox_v, out_v, rec_v, seam_v,
             int(hard_fail), rsha, jid, att, "ACTIVE", "", "",
             lo_ref, json.dumps(lo_obj, ensure_ascii=False), lo_at, actor, ts, ts),
        )
        _log_event(store, project, "evidence_added", division=division, detail={
            "evidence_id": ev_id, "series_id": series_id, "observation_status": obs_status,
            "units": units, "metric_direction": mdir,
            "window_id": window_id, "phase_id": phase_id, "source_id": source_id,
        }, ts=ts)
    return _evidence_view(store.one("SELECT * FROM shape_radio_evidence WHERE id=?", (ev_id,)))


def update_evidence_record(store, project, ev_id, body, *, actor="owner"):
    """Explicitly resolve, retract, or attach later_outcome linkage to a local bounded evidence record."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("update body must be a JSON object")
    ts = now()
    with store.tx():
        r = store.one("SELECT * FROM shape_radio_evidence WHERE id=? AND project=?", (ev_id, project))
        if not r:
            raise LookupError(f"evidence record {ev_id!r} not found in project {project!r}")
        res_st = r["resolution_status"]
        res_note = r["resolution_note"]
        res_at = r["resolved_at"]
        if body.get("resolution_status") is not None:
            cand = str(body["resolution_status"]).strip().upper()
            if cand not in RESOLUTION_STATUSES:
                raise ValueError(f"resolution_status must be one of {RESOLUTION_STATUSES}")
            res_st = cand
            res_at = ts if cand in ("RESOLVED", "RETRACTED") else ""
        if body.get("resolution_note") is not None:
            res_note = str(body["resolution_note"]).strip()[:400]
        lo_ref = r["later_outcome_ref"]
        lo_json = r["later_outcome_json"]
        lo_at = r["later_outcome_at"]
        if body.get("later_outcome_ref") is not None:
            lo_ref = str(body["later_outcome_ref"]).strip()[:160]
            lo_at = ts
        if body.get("later_outcome") is not None:
            if not isinstance(body["later_outcome"], dict):
                raise ValueError("later_outcome must be a JSON object")
            lo_json = json.dumps(body["later_outcome"], ensure_ascii=False)
            lo_at = ts
        store.x(
            "UPDATE shape_radio_evidence SET resolution_status=?, resolution_note=?, resolved_at=?, "
            "later_outcome_ref=?, later_outcome_json=?, later_outcome_at=?, actor=?, updated_at=? WHERE id=?",
            (res_st, res_note, res_at, lo_ref, lo_json, lo_at, actor, ts, ev_id),
        )
        _log_event(store, project, "evidence_updated", division=r["division"], detail={
            "evidence_id": ev_id, "resolution_status": res_st, "later_outcome_ref": lo_ref, "actor": actor,
        }, ts=ts)
    return _evidence_view(store.one("SELECT * FROM shape_radio_evidence WHERE id=?", (ev_id,)))


def list_evidence_records(store, project, *, division=None, include_retracted=False, limit=50):
    """List local bounded evidence records (preserving retracted records when include_retracted=True)."""
    ensure_schema(store)
    sql = "SELECT * FROM shape_radio_evidence WHERE project=?"
    args = [project]
    if division:
        sql += " AND division=?"
        args.append(division)
    if not include_retracted:
        sql += " AND resolution_status != 'RETRACTED'"
    sql += " ORDER BY observed_at DESC, created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit or 50), 200)))
    return [_evidence_view(r) for r in store.q(sql, tuple(args))]


# ---------- Dynamic Per-Seat Target Resolution (ZERO Hardcoded Names, NEVER Wakes Idle Seats) ----------

def resolve_seat_targets(hub, project, cfg):
    """Dynamically resolve `basement`, `middle`, `lead` seats via `nodes.seats()` with strict no-wake invariant."""
    st = nodes.seats(hub, project)
    opted_in = set(cfg.get("active_nudge_seats") or [])
    out = {}
    for s in st.get("seats") or []:
        role = s["role"]
        aid = s.get("agent")
        seat_state = s.get("state") or "empty"
        ag = hub.s.agent(aid) if aid else None
        agent_live = bool(
            aid and seat_state == "live" and ag
            and not ag.get("gone") and not ag.get("paused") and not ag.get("ghost")
            and (ag.get("state") or "idle").lower() not in ("stopped", "collapsed", "stood_down")
        )
        can_deliver_live = (role in opted_in) and agent_live
        out[role] = {
            "seat": role,
            "title": s.get("title") or role,
            "agent": aid,
            "seat_state": seat_state,
            "agent_live": agent_live,
            "opted_in": role in opted_in,
            "can_deliver_live": can_deliver_live,
            "delivery_mode": "live_active_seat" if can_deliver_live else "queued_meter_and_brief",
        }
    return out


# ---------- Sanitized Paired Observations & Strict Adjacent Matched-Series Detectors ----------

def _obs_id(project, division, series_id, entry_id, receipt_sha, job_id, attest_id, val, ts, window_id="", phase_id="", source_id="", units=""):
    raw = f"sr|{project}|{division}|{series_id}|{entry_id}|{receipt_sha}|{job_id}|{attest_id}|{val}|{ts}|{window_id}|{phase_id}|{source_id}|{units}"
    return "obs-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _classify_league_obs_status(row, sec, pval):
    explicit = str(sec.get("observation_status") or "").strip().lower()
    if explicit in OBSERVATION_STATUSES:
        return explicit
    if pval is None:
        if (row.get("belnap") or "U") == "U" or sec.get("pending") is True:
            return "pending"
        return "invalid" if row.get("belnap") == "F" else "unknown"
    if pval == 0.0:
        return "measured_zero"
    return "measured"


def _extract_observations(store, project, division):
    """Extract structured paired observations from league entries + active shape_radio_evidence records.

    Strictly reads ONLY `league_divisions`, `league_entries`, `league_loop_config`, and
    `shape_radio_evidence` (excluding RETRACTED records) — NEVER touches `blind_review_*` tables.
    """
    div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, division))
    if not div:
        raise LookupError(f"division {division!r} not found in project {project!r}")
    div_unit = (div.get("primary_metric") or "units").strip()
    div_dir = (div.get("direction") or "min").strip().lower()
    if div_dir not in METRIC_DIRECTIONS:
        div_dir = "min"

    rows = store.q(
        "SELECT * FROM league_entries WHERE project=? AND division=? ORDER BY updated_at ASC, id ASC",
        (project, division),
    )
    obs = []
    seen = set()
    for r in rows:
        sec = _json_loads(r.get("secondary_json"), {})
        base_ts = str(sec.get("observed_at") or r.get("updated_at") or r.get("created_at") or "")
        ckpts = sec.get("checkpoints") if isinstance(sec.get("checkpoints"), list) and sec.get("checkpoints") else None
        items = ckpts if ckpts else [{}]
        for ck in items:
            if not isinstance(ck, dict):
                continue
            ts = str(ck.get("observed_at") or base_ts)
            pval = _opt_float(ck.get("value", ck.get("primary_value", r.get("primary_value"))))
            cost_val = _opt_float(ck.get("cost_or_size", ck.get("paid_cost", ck.get("gross_cost", ck.get("size_bytes",
                                  sec.get("cost_or_size", sec.get("paid_cost", sec.get("gross_cost", sec.get("size_bytes")))))))))
            err_val = _opt_float(ck.get("error_value", ck.get("error_rate", ck.get("max_err",
                                 sec.get("error_value", sec.get("error_rate", sec.get("max_err")))))))
            proxy_val = _opt_float(ck.get("proxy_delta", ck.get("proxy_gain", ck.get("raw_delta",
                                   sec.get("proxy_delta", sec.get("proxy_gain", sec.get("raw_delta")))))))
            outcome_val = _opt_float(ck.get("outcome_delta", ck.get("paid_delta", ck.get("net_delta",
                                     sec.get("outcome_delta", sec.get("paid_delta", sec.get("net_delta")))))))
            rec_val = _opt_float(ck.get("recovery_delta", ck.get("recovery_slope",
                                 sec.get("recovery_delta", sec.get("recovery_slope")))))
            seam_val = _opt_float(ck.get("seam_delta", sec.get("seam_delta")))
            rsha = str(ck.get("receipt_sha256") or r.get("receipt_sha256") or "")
            jid = str(ck.get("job_id") or r.get("job_id") or "")
            att = str(ck.get("attest_id") or r.get("attest_id") or "")
            reg = str(ck.get("regime") or r.get("regime") or div.get("current_regime") or "")
            series_id = str(ck.get("series_id") or sec.get("series_id") or r["id"])
            win_id = str(ck.get("window_id") or ck.get("window_tag") or sec.get("window_id") or sec.get("window_tag") or "")
            phase_id = str(ck.get("phase_id") or sec.get("phase_id") or reg)
            source_id = str(ck.get("source_id") or sec.get("source_id") or r.get("actor") or "")
            units = str(ck.get("units") or sec.get("units") or sec.get("cost_unit") or div_unit).strip()
            mdir = str(ck.get("metric_direction") or sec.get("metric_direction") or div_dir).strip().lower()
            if mdir not in METRIC_DIRECTIONS:
                mdir = div_dir
            obs_status = _classify_league_obs_status(r, {**sec, **ck}, pval)
            oid = _obs_id(project, division, series_id, r["id"], rsha, jid, att, pval, ts, win_id, phase_id, source_id, units)
            if oid in seen:
                continue
            seen.add(oid)
            measured_fields = {}
            unknown_fields = []
            for k, v in (("primary_value", pval), ("cost_or_size", cost_val), ("error_value", err_val),
                         ("proxy_delta", proxy_val), ("outcome_delta", outcome_val),
                         ("recovery_delta", rec_val), ("seam_delta", seam_val)):
                if v is not None:
                    measured_fields[k] = v
                else:
                    unknown_fields.append(k)
            hard_fail = bool(
                (r.get("belnap") == "F")
                or (sec.get("hard_bound_violated") is True)
                or (sec.get("parity_ok") is False)
                or (sec.get("decode_ok") is False)
            )
            obs.append({
                "obs_id": oid,
                "evidence_id": "",
                "series_id": series_id,
                "entry_id": r["id"],
                "entry_name": r["name"],
                "belnap": r.get("belnap") or "U",
                "units": units,
                "metric_direction": mdir,
                "window_id": win_id,
                "phase_id": phase_id,
                "source_id": source_id,
                "observed_at": ts,
                "observation_status": obs_status,
                "resolution_status": "ACTIVE",
                "later_outcome_ref": "",
                "receipt_sha256": rsha,
                "job_id": jid,
                "attest_id": att,
                "regime": reg,
                "primary_value": pval,
                "cost_or_size": cost_val,
                "error_value": err_val,
                "proxy_delta": proxy_val,
                "outcome_delta": outcome_val,
                "recovery_delta": rec_val,
                "seam_delta": seam_val,
                "hard_fail": hard_fail,
                "measured_fields": measured_fields,
                "unknown_fields": unknown_fields,
            })

    ev_rows = store.q(
        "SELECT * FROM shape_radio_evidence WHERE project=? AND division=? AND resolution_status='ACTIVE' "
        "ORDER BY observed_at ASC, id ASC",
        (project, division),
    )
    for er in ev_rows:
        series_id = (er["series_id"] if "series_id" in er.keys() and er["series_id"] else er["entry_id"])
        mdir = (er["metric_direction"] if "metric_direction" in er.keys() and er["metric_direction"] in METRIC_DIRECTIONS else div_dir)
        oid = _obs_id(
            project, division, series_id, er["entry_id"], er["receipt_sha256"], er["job_id"], er["attest_id"],
            er["primary_value"], er["observed_at"], er["window_id"], er["phase_id"], er["source_id"], er["units"],
        )
        if oid in seen:
            continue
        seen.add(oid)
        measured_fields = {}
        unknown_fields = []
        for k in ("primary_value", "cost_or_size", "error_value", "proxy_delta", "outcome_delta", "recovery_delta", "seam_delta"):
            fv = _opt_float(er[k])
            if fv is not None:
                measured_fields[k] = fv
            else:
                unknown_fields.append(k)
        obs.append({
            "obs_id": oid,
            "evidence_id": er["id"],
            "series_id": series_id,
            "entry_id": er["entry_id"],
            "entry_name": er["entry_id"],
            "belnap": "T" if er["observation_status"] in ("measured", "measured_zero") else "U",
            "units": er["units"],
            "metric_direction": mdir,
            "window_id": er["window_id"],
            "phase_id": er["phase_id"],
            "source_id": er["source_id"],
            "observed_at": er["observed_at"],
            "observation_status": er["observation_status"],
            "resolution_status": er["resolution_status"],
            "later_outcome_ref": er["later_outcome_ref"],
            "receipt_sha256": er["receipt_sha256"],
            "job_id": er["job_id"],
            "attest_id": er["attest_id"],
            "regime": er["phase_id"] or div.get("current_regime") or "",
            "primary_value": _opt_float(er["primary_value"]),
            "cost_or_size": _opt_float(er["cost_or_size"]),
            "error_value": _opt_float(er["error_value"]),
            "proxy_delta": _opt_float(er["proxy_delta"]),
            "outcome_delta": _opt_float(er["outcome_delta"]),
            "recovery_delta": _opt_float(er["recovery_delta"]),
            "seam_delta": _opt_float(er["seam_delta"]),
            "hard_fail": bool(er["hard_fail"]),
            "measured_fields": measured_fields,
            "unknown_fields": unknown_fields,
        })

    obs.sort(key=lambda o: (epoch(o["observed_at"]) or 0.0, o["obs_id"]))
    return div, obs


def _raw_obs_ref(o):
    """Canonical immutable raw observation reference (ALWAYS preserved alongside summaries)."""
    return {
        "obs_id": o["obs_id"],
        "evidence_id": o.get("evidence_id") or "",
        "series_id": o.get("series_id") or o["entry_id"],
        "entry_id": o["entry_id"],
        "units": o.get("units") or "",
        "metric_direction": o.get("metric_direction") or "min",
        "window_id": o.get("window_id") or "",
        "phase_id": o.get("phase_id") or "",
        "source_id": o.get("source_id") or "",
        "observed_at": o["observed_at"],
        "observation_status": o.get("observation_status") or "unknown",
        "resolution_status": o.get("resolution_status") or "ACTIVE",
        "later_outcome_ref": o.get("later_outcome_ref") or "",
        "belnap": o["belnap"],
        "receipt_sha256": o["receipt_sha256"],
        "job_id": o["job_id"],
        "attest_id": o["attest_id"],
        "measured_fields": dict(o["measured_fields"]),
    }


def _series_key(o):
    """Strict within-series pairing key (never pairs across different source, window, phase, units, or direction)."""
    return (
        o["series_id"],
        o["source_id"],
        o["window_id"],
        o["phase_id"],
        o["units"].lower(),
        o["metric_direction"],
    )


def _cohort_key(o):
    """Strict cross-arm cohort key (never compares arms across different window, phase, units, or direction)."""
    return (
        o["window_id"],
        o["phase_id"],
        o["units"].lower(),
        o["metric_direction"],
    )


def detect_shapes_for_division(store, project, division, cfg, *, open_nudges_for_div=()):
    """Run all 8 deterministic per-seat shape detectors using STRICT adjacent matched-series pairing and per-unit floors."""
    div, obs = _extract_observations(store, project, division)
    div_dir = (div.get("direction") or "min").strip().lower()
    if div_dir not in METRIC_DIRECTIONS:
        div_dir = "min"
    div_unit = (div.get("primary_metric") or "units").strip()
    lcfg_row = store.one("SELECT corridor_json FROM league_loop_config WHERE project=?", (project,))
    corridor = _json_loads((lcfg_row or {}).get("corridor_json"), {})

    status_counts = {st: sum(1 for o in obs if o["observation_status"] == st) for st in OBSERVATION_STATUSES}
    meters = []
    signals = []

    def _rec(shape_kind, status, active, mvu, raw_refs, summary, check):
        seat = SHAPE_TO_SEAT[shape_kind]
        m = {
            "project": project,
            "division": division,
            "seat": seat,
            "shape_kind": shape_kind,
            "measurement_status": status,
            "signal_active": bool(active),
            "measured_vs_unknown": {**mvu, "observation_status_counts": dict(status_counts)},
            "raw_observations": raw_refs,
            "summary": summary,
            "smallest_discriminating_check": check,
        }
        meters.append(m)
        if active:
            signals.append(m)

    # --- BASEMENT 1: cost_vs_error_divergence (STRICT adjacent matched steps within same series_key; separate floors!) ---
    ce_by_series = {}
    for o in obs:
        if o["cost_or_size"] is not None and o["error_value"] is not None:
            ce_by_series.setdefault(_series_key(o), []).append(o)
    ce_pairs_checked = 0
    ce_hit = None
    ce_last_pair = None
    for skey, slist in sorted(ce_by_series.items()):
        if len(slist) < 2:
            continue
        c_floor = floor_for(cfg, "cost_or_size", skey[4])
        e_floor = floor_for(cfg, "error_value", skey[4])
        for i in range(1, len(slist)):
            prev_o, curr_o = slist[i - 1], slist[i]
            ce_pairs_checked += 1
            dc = curr_o["cost_or_size"] - prev_o["cost_or_size"]
            de = curr_o["error_value"] - prev_o["error_value"]
            ce_last_pair = (prev_o, curr_o, dc, de, c_floor, e_floor, skey)
            # Divergence on adjacent step: cost shifts beyond cost_floor while error degrades > error_floor
            if (dc > c_floor and de > e_floor) or (dc < -c_floor and de > e_floor):
                ce_hit = (prev_o, curr_o, dc, de, c_floor, e_floor, skey)
    if ce_pairs_checked == 0:
        st_ce = "pending" if status_counts["pending"] > 0 else "unknown"
        _rec("cost_vs_error_divergence", st_ce, False,
             {"measured": {"matched_adjacent_pairs": 0},
              "unknown": ["matched_adjacent_cost_or_size_and_error_value_in_same_series"]},
             [],
             "No adjacent matched-series cost_or_size + error_value pair (cross-source/mixed-unit never paired).",
             "Record >=2 adjacent checkpoints with identical (series_id, source_id, window_id, phase_id, units).")
    elif ce_hit:
        p0, p1, dc, de, cf, ef, skey = ce_hit
        _rec("cost_vs_error_divergence", "measured", True,
             {"measured": {"cost_delta": round(dc, 6), "error_delta": round(de, 6),
                           "cost_floor": cf, "error_floor": ef, "units": p1["units"],
                           "series_key": list(skey), "matched_adjacent_pairs": ce_pairs_checked}, "unknown": []},
             [_raw_obs_ref(p0), _raw_obs_ref(p1)],
             f"Adjacent step cost shifted {dc:+g} {p1['units']} (floor {cf:g}) while error shifted {de:+g} (floor {ef:g}).",
             f"Run 1 isolated paired ablation holding cost near {p0['cost_or_size']:g} {p1['units']} in source={p1['source_id'] or 'same'} to test error recovery.")
    else:
        p0, p1, dc, de, cf, ef, skey = ce_last_pair
        st_ce = "measured_zero" if (dc == 0.0 and de == 0.0) else "measured"
        _rec("cost_vs_error_divergence", st_ce, False,
             {"measured": {"cost_delta": round(dc, 6), "error_delta": round(de, 6),
                           "cost_floor": cf, "error_floor": ef, "matched_adjacent_pairs": ce_pairs_checked}, "unknown": []},
             [_raw_obs_ref(p0), _raw_obs_ref(p1)],
             f"Adjacent matched-series cost/error within floors (dc={dc:+g}, de={de:+g}).",
             "No action needed.")

    # --- BASEMENT 2: recovery_shape_shift (STRICT adjacent steps within same series_key; catches A->B->A inflections!) ---
    rec_by_series = {}
    for o in obs:
        if o["recovery_delta"] is not None:
            rec_by_series.setdefault(_series_key(o), []).append(o)
    rec_hit = None
    rec_pairs = 0
    rec_last = None
    for skey, slist in sorted(rec_by_series.items()):
        if len(slist) < 2:
            continue
        r_floor = floor_for(cfg, "recovery_delta", skey[4])
        for i in range(1, len(slist)):
            r0, r1 = slist[i - 1], slist[i]
            rec_pairs += 1
            rec_last = (r0, r1, r_floor, skey)
            if (r0["recovery_delta"] * r1["recovery_delta"] < 0) and (abs(r1["recovery_delta"] - r0["recovery_delta"]) > r_floor):
                rec_hit = (r0, r1, r_floor, skey)
    if rec_hit:
        r0, r1, rf, skey = rec_hit
        _rec("recovery_shape_shift", "measured", True,
             {"measured": {"prev_recovery": r0["recovery_delta"], "curr_recovery": r1["recovery_delta"],
                           "recovery_floor": rf, "series_key": list(skey)}, "unknown": []},
             [_raw_obs_ref(r0), _raw_obs_ref(r1)],
             f"Adjacent recovery slope inverted ({r0['recovery_delta']:+g} -> {r1['recovery_delta']:+g}, floor={rf:g}).",
             "Replay 1 matched post-step recovery checkpoint in the same series/source to check if inversion persists.")
    elif rec_pairs > 0:
        r0, r1, rf, skey = rec_last
        st_r = "measured_zero" if (r0["recovery_delta"] == 0.0 and r1["recovery_delta"] == 0.0) else "measured"
        _rec("recovery_shape_shift", st_r, False,
             {"measured": {"prev_recovery": r0["recovery_delta"], "curr_recovery": r1["recovery_delta"],
                           "recovery_floor": rf, "matched_adjacent_pairs": rec_pairs}, "unknown": []},
             [_raw_obs_ref(r0), _raw_obs_ref(r1)],
             f"Adjacent recovery shape stable ({r0['recovery_delta']:+g} -> {r1['recovery_delta']:+g}).",
             "No action needed.")
    else:
        # Adjacent 3-point trajectory inflection strictly within identical series_key!
        traj_by_series = {}
        for o in obs:
            if o["primary_value"] is not None and o["observation_status"] in ("measured", "measured_zero"):
                traj_by_series.setdefault(_series_key(o), []).append(o)
        found_shift = None
        for skey, slist in sorted(traj_by_series.items()):
            if len(slist) < 3:
                continue
            p_floor = floor_for(cfg, "primary", skey[4])
            for i in range(2, len(slist)):
                d1 = slist[i - 1]["primary_value"] - slist[i - 2]["primary_value"]
                d2 = slist[i]["primary_value"] - slist[i - 1]["primary_value"]
                if d1 * d2 < 0 and abs(d1) > p_floor and abs(d2) > p_floor:
                    found_shift = (slist[i - 2], slist[i - 1], slist[i], d1, d2, p_floor, skey)
        if found_shift:
            o0, o1, o2, d1, d2, pf, skey = found_shift
            _rec("recovery_shape_shift", "measured", True,
                 {"measured": {"step1_delta": round(d1, 6), "step2_delta": round(d2, 6),
                               "primary_floor": pf, "units": o2["units"], "series_key": list(skey)}, "unknown": []},
                 [_raw_obs_ref(o0), _raw_obs_ref(o1), _raw_obs_ref(o2)],
                 f"Adjacent 3-step trajectory inverted ({d1:+g} then {d2:+g} {o2['units']}, floor={pf:g}).",
                 "Run 1 additional matched step in the same series/window to distinguish oscillation from true rebound.")
        else:
            st_r = "pending" if status_counts["pending"] > 0 else "unknown"
            _rec("recovery_shape_shift", st_r, False,
                 {"measured": {"matched_adjacent_pairs": 0}, "unknown": ["matched_series_recovery_or_3step_trajectory"]},
                 [],
                 "No matched-series recovery pair or 3-step trajectory measured.",
                 "Log >=2 adjacent recovery_delta points or >=3 checkpoints inside one matched series.")

    # --- MIDDLE 3: proxy_vs_outcome_disagreement (separate proxy & outcome floors!) ---
    po_obs = [o for o in obs if o["proxy_delta"] is not None and o["outcome_delta"] is not None]
    if not po_obs:
        st_po = "pending" if status_counts["pending"] > 0 else "unknown"
        _rec("proxy_vs_outcome_disagreement", st_po, False,
             {"measured": [], "unknown": ["proxy_delta", "outcome_delta"]},
             [],
             "Proxy vs outcome paired deltas not measured.",
             "Emit both proxy_delta and outcome_delta on the same matched receipt.")
    else:
        bad_po = []
        for o in po_obs:
            pf = floor_for(cfg, "proxy_delta", o["units"])
            of = floor_for(cfg, "outcome_delta", o["units"])
            if o["proxy_delta"] > pf and o["outcome_delta"] < -of:
                bad_po.append((o, pf, of))
        if bad_po:
            o, pf, of = bad_po[-1]
            _rec("proxy_vs_outcome_disagreement", "measured", True,
                 {"measured": {"proxy_delta": o["proxy_delta"], "outcome_delta": o["outcome_delta"],
                               "proxy_floor": pf, "outcome_floor": of, "units": o["units"]}, "unknown": []},
                 [_raw_obs_ref(o)],
                 f"Proxy gained +{o['proxy_delta']:g} (floor {pf:g}) while verified outcome moved {o['outcome_delta']:+g} (floor {of:g}).",
                 "Audit overhead/rent decomposition between proxy and outcome on this exact receipt before tuning proxy further.")
        else:
            o = po_obs[-1]
            st_po = "measured_zero" if (o["proxy_delta"] == 0.0 and o["outcome_delta"] == 0.0) else "measured"
            _rec("proxy_vs_outcome_disagreement", st_po, False,
                 {"measured": {"proxy_delta": o["proxy_delta"], "outcome_delta": o["outcome_delta"], "units": o["units"]}, "unknown": []},
                 [_raw_obs_ref(o)],
                 "Proxy and outcome deltas aligned within floors.",
                 "No action needed.")

    # --- MIDDLE 4: correlated_multi_arm_failure (strictly within same cohort/phase!) ---
    failed_by_cohort = {}
    for o in obs:
        if o["hard_fail"]:
            ck = (o["window_id"], o["phase_id"] or o["regime"] or "default", o["units"].lower())
            failed_by_cohort.setdefault(ck, {})[o["entry_id"]] = o
    corr = next(((ck, list(em.values())) for ck, em in sorted(failed_by_cohort.items()) if len(em) >= 2), None)
    if corr:
        ck, flist = corr
        _rec("correlated_multi_arm_failure", "measured", True,
             {"measured": {"window_id": ck[0], "phase_id": ck[1], "units": ck[2], "failed_distinct_arms": len(flist)}, "unknown": []},
             [_raw_obs_ref(o) for o in flist[:6]],
             f"{len(flist)} distinct arms failed simultaneously in cohort (window={ck[0] or '*'}, phase={ck[1]}).",
             f"Run 1 shared-harness baseline smoke check in phase {ck[1]!r} to separate harness/env fault from arm failure.")
    else:
        st_cf = "measured" if obs else ("pending" if status_counts["pending"] > 0 else "unknown")
        _rec("correlated_multi_arm_failure", st_cf, False,
             {"measured": {"failed_distinct_arms": max((len(v) for v in failed_by_cohort.values()), default=0)},
              "unknown": ([] if obs else ["observations"])},
             [],
             "No correlated multi-arm failure observed.",
             "No action needed.")

    # --- MIDDLE 5: seam_drift (strictly adjacent window/phase transitions within identical (series_id, source_id, units, direction)!) ---
    explicit_seam = [o for o in obs if o["seam_delta"] is not None]
    if explicit_seam:
        big = [(o, floor_for(cfg, "seam_delta", o["units"])) for o in explicit_seam
               if abs(o["seam_delta"]) > floor_for(cfg, "seam_delta", o["units"])]
        if big:
            o, sf = big[-1]
            _rec("seam_drift", "measured", True,
                 {"measured": {"seam_delta": o["seam_delta"], "seam_floor": sf, "units": o["units"]}, "unknown": []},
                 [_raw_obs_ref(o)],
                 f"Seam drift measured at {o['seam_delta']:+g} {o['units']} (|delta| > floor {sf:g}).",
                 "Compare boundary checkpoint across adjacent window/phase with identical harness inputs.")
        else:
            o = explicit_seam[-1]
            st_sm = "measured_zero" if o["seam_delta"] == 0.0 else "measured"
            _rec("seam_drift", st_sm, False,
                 {"measured": {"seam_delta": o["seam_delta"], "seam_floor": floor_for(cfg, "seam_delta", o["units"])}, "unknown": []},
                 [_raw_obs_ref(o)],
                 "Seam delta within floor.",
                 "No action needed.")
    else:
        seam_by_key = {}
        for o in obs:
            tag = (o["window_id"], o["phase_id"])
            if (o["window_id"] or o["phase_id"]) and o["primary_value"] is not None and o["observation_status"] in ("measured", "measured_zero"):
                sk = (o["series_id"], o["source_id"], o["units"].lower(), o["metric_direction"])
                seam_by_key.setdefault(sk, []).append((tag, o))
        drift_hit = None
        seam_pairs = 0
        for sk, tlist in sorted(seam_by_key.items()):
            sf = floor_for(cfg, "seam_delta", sk[2])
            for i in range(1, len(tlist)):
                t_prev, o_prev = tlist[i - 1]
                t_curr, o_curr = tlist[i]
                if t_prev == t_curr:
                    continue  # same window & phase; not a seam boundary
                seam_pairs += 1
                d = o_curr["primary_value"] - o_prev["primary_value"]
                if abs(d) > sf:
                    drift_hit = (o_prev, o_curr, d, sf, sk)
        if drift_hit:
            o0, o1, d, sf, sk = drift_hit
            l0 = f"{o0['window_id']}/{o0['phase_id']}".strip("/")
            l1 = f"{o1['window_id']}/{o1['phase_id']}".strip("/")
            _rec("seam_drift", "measured", True,
                 {"measured": {"from_seam": l0, "to_seam": l1, "delta": round(d, 6),
                               "seam_floor": sf, "units": o1["units"], "cross_seam_key": list(sk)}, "unknown": []},
                 [_raw_obs_ref(o0), _raw_obs_ref(o1)],
                 f"Adjacent seam drift of {d:+g} {o1['units']} across {l0} -> {l1} (floor {sf:g}).",
                 "Re-evaluate identical baseline across both adjacent seam tags from the same source.")
        else:
            st_sm = "measured" if seam_pairs > 0 else ("pending" if status_counts["pending"] > 0 else "unknown")
            _rec("seam_drift", st_sm, False,
                 {"measured": {"adjacent_seam_pairs": seam_pairs},
                  "unknown": ([] if seam_pairs > 0 else ["same_source_same_unit_adjacent_seam_pair"])},
                 [],
                 "No cross-seam drift detected (cross-source/mixed-unit pairs excluded).",
                 "Tag adjacent boundary checkpoints with window_id/phase_id inside one matched source & unit.")

    # --- LEAD 6: rank_reversal (STRICTLY within identical (window_id, phase_id, units, metric_direction) cohort!) ---
    priced_by_cohort = {}
    for o in obs:
        if o["primary_value"] is not None and o["observation_status"] in ("measured", "measured_zero"):
            priced_by_cohort.setdefault(_cohort_key(o), []).append(o)
    rev_hit = None
    max_distinct = 0
    for ckey, clist in sorted(priced_by_cohort.items()):
        c_dir = ckey[3]
        p_floor = floor_for(cfg, "primary", ckey[2])
        latest = {}
        prev_leader = None
        prev_leader_obs = None
        for o in clist:
            latest[o["entry_id"]] = o
            max_distinct = max(max_distinct, len(latest))
            if len(latest) < 2:
                continue
            ranked = sorted(
                latest.values(),
                key=lambda x: (x["primary_value"] if c_dir == "min" else -x["primary_value"], x["entry_id"]),
            )
            top, sec_o = ranked[0], ranked[1]
            margin = (sec_o["primary_value"] - top["primary_value"]) if c_dir == "min" else (top["primary_value"] - sec_o["primary_value"])
            if not (margin > p_floor):
                continue
            if prev_leader is None:
                prev_leader = top["entry_id"]
                prev_leader_obs = top
            elif top["entry_id"] != prev_leader:
                rev_hit = (prev_leader_obs, top, margin, p_floor, ckey)
                prev_leader = top["entry_id"]
                prev_leader_obs = top
    if rev_hit:
        o_old, o_new, margin, pf, ckey = rev_hit
        _rec("rank_reversal", "measured", True,
             {"measured": {"margin": round(margin, 6), "direction": ckey[3], "units": o_new["units"],
                           "primary_floor": pf, "cohort_key": list(ckey)}, "unknown": []},
             [_raw_obs_ref(o_old), _raw_obs_ref(o_new)],
             f"Matched-cohort rank reversal: new leader beats prior leader by {margin:g} {o_new['units']} (dir={ckey[3]}, floor={pf:g}).",
             "Run 1 paired head-to-head confirmation on the same window/phase/unit before updating division priority.")
    else:
        st_rr = "measured" if max_distinct >= 2 else ("pending" if status_counts["pending"] > 0 else "unknown")
        _rec("rank_reversal", st_rr, False,
             {"measured": {"max_distinct_arms_in_matched_cohort": max_distinct},
              "unknown": ([] if max_distinct >= 2 else ["second_arm_in_same_window_phase_unit_cohort"])},
             [],
             "No material rank reversal in any matched cohort (mixed-unit/cross-window never compared).",
             "No action needed.")

    # --- LEAD 7: budget_or_threshold_crossing (strict unit & direction match against division bound!) ---
    tgt = _opt_float(div.get("target_value"))
    cdiv = str(corridor.get("division") or "").strip()
    cor_lo = _opt_float(corridor.get("L")) if (corridor and cdiv in ("", "*", division)) else None
    cor_hi = _opt_float(corridor.get("H")) if (corridor and cdiv in ("", "*", division)) else None
    matched_bound_obs = [
        o for o in obs
        if o["primary_value"] is not None
        and o["observation_status"] in ("measured", "measured_zero")
        and o["units"].lower() == div_unit.lower()
        and o["metric_direction"] == div_dir
    ]
    if tgt is None and cor_lo is None and cor_hi is None:
        _rec("budget_or_threshold_crossing", "unknown", False,
             {"measured": [], "unknown": ["target_value_or_corridor_bound"]},
             [],
             "No declared target_value or corridor bound configured for division.",
             "Declare target_value on division or corridor L/H bounds to monitor threshold crossings.")
    elif not matched_bound_obs:
        st_bt = "pending" if status_counts["pending"] > 0 else "unknown"
        _rec("budget_or_threshold_crossing", st_bt, False,
             {"measured": {"target_value": tgt, "corridor_low": cor_lo, "corridor_high": cor_hi,
                           "expected_units": div_unit, "expected_direction": div_dir},
              "unknown": ["unit_and_direction_matched_primary_value"]},
             [],
             "Bound configured but no unit+direction-matched primary_value yet.",
             f"Log a measured primary_value in units={div_unit!r} direction={div_dir!r}.")
    else:
        cur_o = matched_bound_obs[-1]
        v = cur_o["primary_value"]
        pf = floor_for(cfg, "primary", div_unit)
        crossed = False
        why = "Within configured bounds."
        if tgt is not None:
            if div_dir == "min" and v <= tgt - pf:
                crossed = True
                why = f"Measured {v:g} {div_unit} beat target <= {tgt:g} by >= {pf:g}."
            elif div_dir == "max" and v >= tgt + pf:
                crossed = True
                why = f"Measured {v:g} {div_unit} beat target >= {tgt:g} by >= {pf:g}."
        if not crossed and cor_lo is not None and v < cor_lo - pf:
            crossed = True
            why = f"Measured {v:g} {div_unit} crossed below corridor_low {cor_lo:g}."
        if not crossed and cor_hi is not None and v > cor_hi + pf:
            crossed = True
            why = f"Measured {v:g} {div_unit} crossed above corridor_high {cor_hi:g}."
        st_bt = "measured_zero" if v == 0.0 else "measured"
        _rec("budget_or_threshold_crossing", st_bt, crossed,
             {"measured": {"current_value": v, "target_value": tgt, "corridor_low": cor_lo,
                           "corridor_high": cor_hi, "primary_floor": pf, "units": div_unit, "direction": div_dir}, "unknown": []},
             [_raw_obs_ref(cur_o)],
             why,
             "Confirm receipt provenance and parity check before deciding whether to widen or freeze spend.")

    # --- LEAD 8: unresolved_cross_layer_tradeoff ---
    base_sig = [s for s in signals if s["seat"] == "basement"] + [n for n in open_nudges_for_div if n.get("seat") == "basement"]
    mid_sig = [s for s in signals if s["seat"] == "middle"] + [n for n in open_nudges_for_div if n.get("seat") == "middle"]
    if base_sig and mid_sig:
        raw_combo = []
        seen_r = set()
        for src in (base_sig[0], mid_sig[0]):
            rlist = src.get("raw_observations") if isinstance(src.get("raw_observations"), list) else _json_loads(src.get("raw_observations_json"), [])
            for ritem in rlist:
                oid = ritem.get("obs_id")
                if oid and oid not in seen_r:
                    seen_r.add(oid)
                    raw_combo.append(ritem)
        _rec("unresolved_cross_layer_tradeoff", "measured", True,
             {"measured": {"basement_shape": base_sig[0]["shape_kind"], "middle_shape": mid_sig[0]["shape_kind"]}, "unknown": []},
             raw_combo,
             f"Unresolved cross-layer tradeoff: basement ({base_sig[0]['shape_kind']}) + middle ({mid_sig[0]['shape_kind']}) both flagged.",
             "Arbitrate priority with 1 bounded discriminating check before launching further iterations on either layer.")
    else:
        _rec("unresolved_cross_layer_tradeoff", "measured", False,
             {"measured": {"basement_flagged": bool(base_sig), "middle_flagged": bool(mid_sig)}, "unknown": []},
             [],
             "No simultaneous basement + middle cross-layer conflict.",
             "No action needed.")

    return meters, signals


# ---------- Sleep Mode & Wake-Up Brief ----------

def build_wakeup_brief(store, project, *, max_items=5, sleep_session_id=None, generated_at=None):
    """Build concise Wake-Up Brief of unresolved questions + smallest discriminating check + raw obs ledger."""
    ensure_schema(store)
    lim = max(1, min(int(max_items or 5), 12))
    rows = store.q(
        "SELECT * FROM shape_radio_nudges WHERE project=? AND status='OPEN' "
        "ORDER BY CASE seat WHEN 'lead' THEN 0 WHEN 'middle' THEN 1 ELSE 2 END, created_at DESC LIMIT ?",
        (project, lim),
    )
    items = []
    raw_ledger = []
    seen_obs = set()
    for r in rows:
        raw_obs = _json_loads(r["raw_observations_json"], [])
        for o in raw_obs:
            oid = o.get("obs_id")
            if oid and oid not in seen_obs:
                seen_obs.add(oid)
                raw_ledger.append(o)
        items.append({
            "nudge_id": r["id"],
            "division": r["division"],
            "seat": r["seat"],
            "shape_kind": r["shape_kind"],
            "delivery_mode": r["delivery_mode"],
            "created_at": r["created_at"],
            "summary": r["summary"],
            "smallest_discriminating_check": r["smallest_discriminating_check"],
            "measured_vs_unknown": _json_loads(r["measured_vs_unknown_json"], {}),
            "later_outcome_ref": r["later_outcome_ref"] if "later_outcome_ref" in r.keys() else "",
            "raw_observations": raw_obs,
        })
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "sleep_session_id": sleep_session_id or "",
        "generated_at": generated_at or now(),
        "unresolved_count": len(items),
        "unresolved_items": items,
        "raw_observation_ledger": raw_ledger,
        "preserves_raw_observations": True,
        "review_and_nudge_only": True,
        "paid_spend_allowed": False,
    }


def _active_sleep_session(store, project):
    return store.one(
        "SELECT * FROM shape_radio_sleep_sessions WHERE project=? AND state='ACTIVE' ORDER BY started_at DESC LIMIT 1",
        (project,),
    )


def set_sleep_mode(hub, project, action, *, hours=None, window=None, tz=None, nightly=None, actor="owner", now_s=None):
    """Arm (`on`) or end (`off`) opt-in owner-asleep hard-thinking mode (supports recurring nightly DST-aware ZoneInfo)."""
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    ts = iso_from_epoch(now_ep)
    cfg = get_config(store, project)
    act = (action or "").strip().lower()
    if act not in ("on", "off"):
        raise ValueError("sleep action must be 'on' or 'off'")

    if act == "on":
        if _is_halted(hub):
            raise ValueError("fleet HALT is active; cannot arm overnight sleep mode")
        patch = {"sleep_mode_enabled": True}
        tz_eff = _validate_tz(tz) if tz is not None else cfg["sleep_tz"]
        patch["sleep_tz"] = tz_eff
        win_eff = str(window).strip() if window is not None else cfg["sleep_window_local"]
        if win_eff:
            patch["sleep_window_local"] = win_eff
        use_nightly = bool(nightly) if nightly is not None else (bool(win_eff) and hours is None)

        if use_nightly:
            if not win_eff:
                raise ValueError("--nightly requires --window HH:MM-HH:MM (e.g. --window 23:45-07:00 --tz America/Los_Angeles --nightly)")
            patch["sleep_nightly"] = True
            patch["sleep_until_at"] = ""
            cfg = set_config(store, project, patch, actor=actor)
            in_win, win_end_ep = in_tz_sleep_window(win_eff, tz_eff, now_ep)
            if in_win and cfg["enabled"]:
                revert_iso = iso_from_epoch(win_end_ep)
                with store.tx():
                    cur = _active_sleep_session(store, project)
                    if not cur:
                        sid = new_id("srsleep")
                        store.x(
                            "INSERT INTO shape_radio_sleep_sessions("
                            "  id,project,state,trigger_mode,tz,window_local,started_at,scheduled_revert_at,"
                            "  max_nudges,max_review_tokens,max_local_jobs,updated_at"
                            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (sid, project, "ACTIVE", "nightly_window", tz_eff, win_eff, ts, revert_iso,
                             cfg["max_overnight_nudges"], cfg["max_overnight_review_tokens"],
                             cfg["max_overnight_local_jobs"], ts),
                        )
                        _log_event(store, project, "sleep_started", detail={
                            "session_id": sid, "trigger_mode": "nightly_window",
                            "tz": tz_eff, "window_local": win_eff, "revert_at": revert_iso, "actor": actor,
                        }, ts=ts)
            return status_view(hub, project)

        hrs = float(hours) if hours is not None else 8.0
        if not (0.25 <= hrs <= 16.0):
            raise ValueError("sleep hours must be in [0.25, 16.0]")
        revert_iso = iso_from_epoch(now_ep + hrs * 3600.0)
        patch["sleep_until_at"] = revert_iso
        cfg = set_config(store, project, patch, actor=actor)
        with store.tx():
            cur = _active_sleep_session(store, project)
            if not cur:
                sid = new_id("srsleep")
                store.x(
                    "INSERT INTO shape_radio_sleep_sessions("
                    "  id,project,state,trigger_mode,tz,window_local,started_at,scheduled_revert_at,"
                    "  max_nudges,max_review_tokens,max_local_jobs,updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, project, "ACTIVE", "manual", tz_eff, win_eff, ts, revert_iso,
                     cfg["max_overnight_nudges"], cfg["max_overnight_review_tokens"],
                     cfg["max_overnight_local_jobs"], ts),
                )
                _log_event(store, project, "sleep_started", detail={"session_id": sid, "revert_at": revert_iso, "actor": actor}, ts=ts)
            else:
                store.x("UPDATE shape_radio_sleep_sessions SET scheduled_revert_at=?, updated_at=? WHERE id=?",
                        (revert_iso, ts, cur["id"]))
        return status_view(hub, project)

    brief = build_wakeup_brief(store, project, max_items=cfg["max_wakeup_brief_items"], generated_at=ts)
    with store.tx():
        cur = _active_sleep_session(store, project)
        if cur:
            brief["sleep_session_id"] = cur["id"]
            store.x(
                "UPDATE shape_radio_sleep_sessions SET state='MANUALLY_ENDED', reverted_at=?, "
                "revert_reason=?, wakeup_brief_json=?, raw_observation_ledger_json=?, updated_at=? WHERE id=?",
                (ts, f"manual_off_by_{actor}", json.dumps(brief, ensure_ascii=False),
                 json.dumps(brief["raw_observation_ledger"], ensure_ascii=False), ts, cur["id"]),
            )
            _log_event(store, project, "sleep_ended_manual", detail={"session_id": cur["id"], "actor": actor}, ts=ts)
        store.x(
            "UPDATE shape_radio_config SET sleep_mode_enabled=0, sleep_nightly=0, sleep_until_at='', updated_at=?, actor=? WHERE project=?",
            (ts, actor, project),
        )
    return {"config": get_config(store, project), "wakeup_brief": brief}


def record_sleep_usage(store, project, *, review_tokens=0, local_jobs=0, now_s=None):
    """Account bounded overnight local-compute & token usage against active sleep session caps (fail-closed)."""
    ensure_schema(store)
    ts = iso_from_epoch(now_s) if now_s is not None else now()
    with store.tx():
        s = _active_sleep_session(store, project)
        if not s:
            return {"ok": False, "reason": "no_active_sleep_session"}
        new_toks = int(s["review_tokens_used"] or 0) + max(0, int(review_tokens or 0))
        new_jobs = int(s["local_jobs_used"] or 0) + max(0, int(local_jobs or 0))
        if new_toks > int(s["max_review_tokens"]):
            return {"ok": False, "reason": "overnight_review_token_cap_exceeded",
                    "used": int(s["review_tokens_used"]), "cap": int(s["max_review_tokens"])}
        if new_jobs > int(s["max_local_jobs"]):
            return {"ok": False, "reason": "overnight_local_job_cap_exceeded",
                    "used": int(s["local_jobs_used"]), "cap": int(s["max_local_jobs"])}
        store.x(
            "UPDATE shape_radio_sleep_sessions SET review_tokens_used=?, local_jobs_used=?, updated_at=? WHERE id=?",
            (new_toks, new_jobs, ts, s["id"]),
        )
        return {"ok": True, "session_id": s["id"], "review_tokens_used": new_toks, "local_jobs_used": new_jobs,
                "max_review_tokens": int(s["max_review_tokens"]), "max_local_jobs": int(s["max_local_jobs"])}


def _reconcile_sleep_session(hub, project, cfg, *, now_ep, dry_run=False):
    """Activate sleep session when opted-in DST-aware nightly window or manual timer is active; revert at daytime or HALT."""
    store = hub.s
    ts = iso_from_epoch(now_ep)
    halted = _is_halted(hub)
    cur = _active_sleep_session(store, project)
    tz_eff = cfg.get("sleep_tz") or DEFAULT_SLEEP_TZ

    want_active = False
    trigger_mode = ""
    revert_iso = ""
    if cfg["enabled"] and cfg["sleep_mode_enabled"] and not halted:
        if cfg["sleep_until_at"]:
            u_ep = epoch(cfg["sleep_until_at"])
            if u_ep is not None and now_ep < u_ep:
                want_active = True
                trigger_mode = "manual"
                revert_iso = cfg["sleep_until_at"]
        if not want_active and cfg["sleep_window_local"]:
            in_win, win_end_ep = in_tz_sleep_window(cfg["sleep_window_local"], tz_eff, now_ep)
            if in_win:
                want_active = True
                trigger_mode = "nightly_window" if cfg.get("sleep_nightly") else "window"
                revert_iso = iso_from_epoch(win_end_ep)

    if cur and (not want_active or (cur.get("scheduled_revert_at") and now_ep >= (epoch(cur["scheduled_revert_at"]) or 0.0))):
        reason = "fleet_halt" if halted else ("disabled" if not (cfg["enabled"] and cfg["sleep_mode_enabled"]) else "daytime_auto_revert")
        new_state = "HALTED_PAUSED" if halted else "REVERTED_DAYTIME"
        brief = build_wakeup_brief(store, project, max_items=cfg["max_wakeup_brief_items"],
                                   sleep_session_id=cur["id"], generated_at=ts)
        if not dry_run:
            with store.tx():
                store.x(
                    "UPDATE shape_radio_sleep_sessions SET state=?, reverted_at=?, revert_reason=?, "
                    "wakeup_brief_json=?, raw_observation_ledger_json=?, updated_at=? WHERE id=?",
                    (new_state, ts, reason, json.dumps(brief, ensure_ascii=False),
                     json.dumps(brief["raw_observation_ledger"], ensure_ascii=False), ts, cur["id"]),
                )
                if cfg["sleep_until_at"] and (epoch(cfg["sleep_until_at"]) or 0.0) <= now_ep:
                    store.x("UPDATE shape_radio_config SET sleep_until_at='', updated_at=? WHERE project=?", (ts, project))
                _log_event(store, project, "sleep_reverted", detail={
                    "session_id": cur["id"], "state": new_state, "reason": reason,
                    "tz": tz_eff, "unresolved_count": brief["unresolved_count"],
                }, ts=ts)
        return {"active": False, "reverted": True, "reason": reason, "session_id": cur["id"],
                "tz": tz_eff, "wakeup_brief": brief}

    if not cur and want_active:
        sid = new_id("srsleep")
        if not dry_run:
            with store.tx():
                store.x(
                    "INSERT INTO shape_radio_sleep_sessions("
                    "  id,project,state,trigger_mode,tz,window_local,started_at,scheduled_revert_at,"
                    "  max_nudges,max_review_tokens,max_local_jobs,updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, project, "ACTIVE", trigger_mode, tz_eff, cfg["sleep_window_local"], ts, revert_iso,
                     cfg["max_overnight_nudges"], cfg["max_overnight_review_tokens"],
                     cfg["max_overnight_local_jobs"], ts),
                )
                _log_event(store, project, "sleep_started", detail={
                    "session_id": sid, "trigger_mode": trigger_mode, "tz": tz_eff,
                    "window_local": cfg["sleep_window_local"], "revert_at": revert_iso,
                }, ts=ts)
            cur = _active_sleep_session(store, project)
        else:
            return {"active": True, "would_start": True, "trigger_mode": trigger_mode,
                    "tz": tz_eff, "window_local": cfg["sleep_window_local"], "scheduled_revert_at": revert_iso}

    if cur:
        return {
            "active": True,
            "session_id": cur["id"],
            "trigger_mode": cur["trigger_mode"],
            "tz": cur["tz"] if "tz" in cur.keys() and cur["tz"] else tz_eff,
            "window_local": cur["window_local"] if "window_local" in cur.keys() else cfg["sleep_window_local"],
            "scheduled_revert_at": cur["scheduled_revert_at"],
            "nudges_emitted": int(cur["nudges_emitted"] or 0),
            "max_nudges": int(cur["max_nudges"] or cfg["max_overnight_nudges"]),
            "review_tokens_used": int(cur["review_tokens_used"] or 0),
            "max_review_tokens": int(cur["max_review_tokens"] or cfg["max_overnight_review_tokens"]),
            "local_jobs_used": int(cur["local_jobs_used"] or 0),
            "max_local_jobs": int(cur["max_local_jobs"] or cfg["max_overnight_local_jobs"]),
        }
    return {"active": False, "reverted": False, "tz": tz_eff}


# ---------- Main Deterministic Tick Hook ----------

def _target_divisions(store, project, cfg):
    divs = list(cfg.get("divisions") or [])
    if divs:
        return divs
    return [r["slug"] for r in store.q("SELECT slug FROM league_divisions WHERE project=? ORDER BY updated_at DESC, slug ASC", (project,))]


def tick(hub, project=None, *, dry_run=False, now_s=None, ignore_opt_in=False):
    """Deterministic Shape Radio reconciler hooked onto `league.tick()` (default OFF, zero new timers)."""
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    ts = iso_from_epoch(now_ep)
    if not dry_run:
        ignore_opt_in = False

    if project:
        projs = [project]
    else:
        projs = [r["project"] for r in store.q("SELECT project FROM shape_radio_config WHERE enabled=1")]
        for r in store.q("SELECT DISTINCT project FROM shape_radio_sleep_sessions WHERE state='ACTIVE'"):
            if r["project"] not in projs:
                projs.append(r["project"])

    results = []
    for proj in projs:
        cfg = get_config(store, proj)
        sleep_state = _reconcile_sleep_session(hub, proj, cfg, now_ep=now_ep, dry_run=dry_run)
        seat_targets = resolve_seat_targets(hub, proj, cfg)
        eff_cool_min = float(cfg["cooldown_minutes"]) * (float(cfg["overnight_cooldown_scale"]) if sleep_state.get("active") else 1.0)

        pres = {
            "schema": SCHEMA_VERSION,
            "project": proj,
            "enabled": cfg["enabled"],
            "dry_run": bool(dry_run),
            "sleep": sleep_state,
            "effective_cooldown_minutes": round(eff_cool_min, 2),
            "seats": seat_targets,
            "pairing_schema": dict(PAIRING_SCHEMA),
            "boundaries": dict(BOUNDARIES),
            "meter_state": {"items": []},
            "nudge_state": {"emitted": [], "suppressed": []},
            "meters": [],
            "emitted": [],
            "suppressed": [],
        }

        if not cfg["enabled"] and not ignore_opt_in:
            if dry_run:
                for div_slug in _target_divisions(store, proj, cfg)[:4]:
                    try:
                        meters, _sigs = detect_shapes_for_division(store, proj, div_slug, cfg)
                        pres["meters"].extend(meters)
                    except LookupError:
                        continue
                pres["meter_state"]["items"] = list(pres["meters"])
            results.append(pres)
            continue

        for div_slug in _target_divisions(store, proj, cfg):
            open_for_div = store.q(
                "SELECT * FROM shape_radio_nudges WHERE project=? AND division=? AND status='OPEN'",
                (proj, div_slug),
            )
            try:
                meters, signals = detect_shapes_for_division(store, proj, div_slug, cfg, open_nudges_for_div=open_for_div)
            except LookupError:
                continue

            if not dry_run:
                with store.tx():
                    for m in meters:
                        store.x(
                            """INSERT INTO shape_radio_meters(
                                 project, division, seat, shape_kind, measurement_status, signal_active,
                                 measured_vs_unknown_json, raw_observations_json, summary,
                                 smallest_discriminating_check, updated_at
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(project, division, seat, shape_kind) DO UPDATE SET
                                 measurement_status=excluded.measurement_status,
                                 signal_active=excluded.signal_active,
                                 measured_vs_unknown_json=excluded.measured_vs_unknown_json,
                                 raw_observations_json=excluded.raw_observations_json,
                                 summary=excluded.summary,
                                 smallest_discriminating_check=excluded.smallest_discriminating_check,
                                 updated_at=excluded.updated_at""",
                            (proj, div_slug, m["seat"], m["shape_kind"], m["measurement_status"], int(m["signal_active"]),
                             json.dumps(m["measured_vs_unknown"], ensure_ascii=False),
                             json.dumps(m["raw_observations"], ensure_ascii=False),
                             m["summary"], m["smallest_discriminating_check"], ts),
                        )
            pres["meters"].extend(meters)

            for sig in signals:
                seat = sig["seat"]
                obs_key = "|".join(sorted(o["obs_id"] for o in sig["raw_observations"]))
                fp = hashlib.sha256(f"srad:v1:{proj}:{div_slug}:{seat}:{sig['shape_kind']}:{obs_key}".encode("utf-8")).hexdigest()[:24]

                if store.one("SELECT id FROM shape_radio_nudges WHERE project=? AND fingerprint=?", (proj, fp)):
                    pres["suppressed"].append({"division": div_slug, "seat": seat, "shape_kind": sig["shape_kind"], "reason": "duplicate_fingerprint"})
                    continue

                open_seat = int((store.one(
                    "SELECT COUNT(*) AS n FROM shape_radio_nudges WHERE project=? AND seat=? AND status='OPEN'",
                    (proj, seat),
                ) or {}).get("n") or 0)
                if open_seat >= int(cfg["max_open_nudges_per_seat"]):
                    pres["suppressed"].append({"division": div_slug, "seat": seat, "shape_kind": sig["shape_kind"], "reason": "seat_open_cap"})
                    continue

                last_n = store.one(
                    "SELECT MAX(created_at) AS ts FROM shape_radio_nudges WHERE project=? AND seat=?",
                    (proj, seat),
                )
                last_ep = epoch((last_n or {}).get("ts"))
                if last_ep is not None and (now_ep - last_ep) < eff_cool_min * 60.0:
                    pres["suppressed"].append({"division": div_slug, "seat": seat, "shape_kind": sig["shape_kind"], "reason": "seat_cooldown"})
                    continue

                sleep_sid = ""
                if sleep_state.get("active") and sleep_state.get("session_id"):
                    sleep_sid = sleep_state["session_id"]
                    srow = store.one("SELECT nudges_emitted, max_nudges FROM shape_radio_sleep_sessions WHERE id=?", (sleep_sid,))
                    if srow and int(srow["nudges_emitted"] or 0) >= int(srow["max_nudges"] or cfg["max_overnight_nudges"]):
                        pres["suppressed"].append({"division": div_slug, "seat": seat, "shape_kind": sig["shape_kind"], "reason": "overnight_nudge_cap"})
                        continue

                starget = seat_targets.get(seat) or {"agent": None, "can_deliver_live": False, "delivery_mode": "queued_meter_and_brief"}
                target_agent = starget["agent"] or ""
                dmode = starget["delivery_mode"]

                nudge_id = new_id("srn")
                rec_out = {
                    "id": nudge_id,
                    "division": div_slug,
                    "seat": seat,
                    "shape_kind": sig["shape_kind"],
                    "fingerprint": fp,
                    "target_agent": target_agent,
                    "delivery_mode": dmode,
                    "woke_seat": False,
                    "summary": sig["summary"],
                    "smallest_discriminating_check": sig["smallest_discriminating_check"],
                    "raw_observations": sig["raw_observations"],
                }

                if not dry_run:
                    with store.tx():
                        store.x(
                            "INSERT INTO shape_radio_nudges("
                            "  id,project,division,seat,shape_kind,fingerprint,status,severity,"
                            "  target_agent,delivery_mode,woke_seat,sleep_session_id,summary,"
                            "  smallest_discriminating_check,measured_vs_unknown_json,raw_observations_json,"
                            "  actor,created_at,updated_at"
                            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (nudge_id, proj, div_slug, seat, sig["shape_kind"], fp, "OPEN", "review",
                             target_agent, dmode, 0, sleep_sid, sig["summary"],
                             sig["smallest_discriminating_check"],
                             json.dumps(sig["measured_vs_unknown"], ensure_ascii=False),
                             json.dumps(sig["raw_observations"], ensure_ascii=False),
                             "host", ts, ts),
                        )
                        if sleep_sid:
                            store.x(
                                "UPDATE shape_radio_sleep_sessions SET nudges_emitted=nudges_emitted+1, updated_at=? WHERE id=?",
                                (ts, sleep_sid),
                            )
                        _log_event(store, proj, "nudge_emitted", division=div_slug, seat=seat, detail={
                            "nudge_id": nudge_id, "shape_kind": sig["shape_kind"], "delivery_mode": dmode,
                            "target_agent": target_agent, "woke_seat": False,
                        }, ts=ts)
                    if dmode == "live_active_seat" and target_agent and hasattr(store, "enqueue"):
                        obs_tags = ", ".join(f"{o['obs_id']}@{o['observed_at']}" for o in sig["raw_observations"][:4])
                        msg_body = (
                            f"[SHAPE RADIO NUDGE ({seat.upper()}) — REVIEW ONLY; 0 auto-promote/spend] "
                            f"{proj}/{div_slug} [{sig['shape_kind']}] ({nudge_id}): {sig['summary']} "
                            f"Smallest check: {sig['smallest_discriminating_check']} "
                            f"| Raw obs: {obs_tags} (`sb radio ack {nudge_id}`)"
                        )
                        try:
                            store.enqueue(target_agent, msg_body, frm="system", idem=f"srad:{nudge_id}", sterile=True)
                        except Exception:
                            pass
                pres["emitted"].append(rec_out)

        pres["meter_state"]["items"] = list(pres["meters"])
        pres["nudge_state"]["emitted"] = list(pres["emitted"])
        pres["nudge_state"]["suppressed"] = list(pres["suppressed"])
        results.append(pres)
    return {"schema": SCHEMA_VERSION, "dry_run": bool(dry_run), "results": results}


# ---------- Disposition & Read Views (Explicit Meter State vs Nudge State Separation) ----------

def decide_nudge(store, project, nudge_id, action, *, note="", later_outcome_ref="", later_outcome=None, actor="owner"):
    """Acknowledge, defer, resolve, or retract a shape radio nudge with optional later_outcome linkage."""
    ensure_schema(store)
    act = (action or "").strip().lower()
    st_map = {"ack": "ACKED", "defer": "DEFERRED", "resolve": "RESOLVED", "retract": "RETRACTED"}
    if act not in st_map:
        raise ValueError("action must be ack, defer, resolve, or retract")
    ts = now()
    with store.tx():
        row = store.one("SELECT * FROM shape_radio_nudges WHERE id=? AND project=?", (nudge_id, project))
        if not row:
            raise LookupError(f"shape radio nudge {nudge_id!r} not found in project {project!r}")
        lo_ref = str(later_outcome_ref or row["later_outcome_ref"] or "").strip()[:160]
        lo_json = json.dumps(later_outcome, ensure_ascii=False) if isinstance(later_outcome, dict) else (row["later_outcome_json"] or "{}")
        store.x(
            "UPDATE shape_radio_nudges SET status=?, note=?, later_outcome_ref=?, later_outcome_json=?, actor=?, updated_at=? WHERE id=?",
            (st_map[act], str(note or "")[:400], lo_ref, lo_json, actor, ts, nudge_id),
        )
        _log_event(store, project, f"nudge_{act}", division=row["division"], seat=row["seat"],
                   detail={"nudge_id": nudge_id, "status": st_map[act], "later_outcome_ref": lo_ref, "actor": actor}, ts=ts)
    r = store.one("SELECT * FROM shape_radio_nudges WHERE id=?", (nudge_id,))
    return {
        "id": r["id"], "project": r["project"], "division": r["division"], "seat": r["seat"],
        "shape_kind": r["shape_kind"], "status": r["status"], "delivery_mode": r["delivery_mode"],
        "summary": r["summary"], "smallest_discriminating_check": r["smallest_discriminating_check"],
        "raw_observations": _json_loads(r["raw_observations_json"], []),
        "later_outcome_ref": r["later_outcome_ref"],
        "later_outcome": _json_loads(r["later_outcome_json"], {}),
        "note": r["note"], "updated_at": r["updated_at"],
    }


def status_view(hub, project, *, include_all=False, limit=20):
    """Project-scoped shape radio view separating durable `meter_state` from active `nudge_state`."""
    store = hub.s
    ensure_schema(store)
    cfg = get_config(store, project)
    seats = resolve_seat_targets(hub, project, cfg)
    meters = store.q(
        "SELECT * FROM shape_radio_meters WHERE project=? ORDER BY division ASC, seat ASC, shape_kind ASC",
        (project,),
    )
    where_st = "" if include_all else " AND status='OPEN'"
    nudges = store.q(
        f"SELECT * FROM shape_radio_nudges WHERE project=?{where_st} ORDER BY created_at DESC LIMIT ?",
        (project, max(1, min(int(limit or 20), 100))),
    )
    all_nudge_counts = {}
    for cr in store.q("SELECT status, COUNT(*) AS n FROM shape_radio_nudges WHERE project=? GROUP BY status", (project,)):
        all_nudge_counts[cr["status"]] = int(cr["n"])
    sessions = store.q(
        "SELECT * FROM shape_radio_sleep_sessions WHERE project=? ORDER BY started_at DESC LIMIT 5",
        (project,),
    )
    evidence = list_evidence_records(store, project, include_retracted=include_all, limit=limit)

    meter_items = [
        {
            "division": m["division"], "seat": m["seat"], "shape_kind": m["shape_kind"],
            "measurement_status": m["measurement_status"], "signal_active": bool(m["signal_active"]),
            "measured_vs_unknown": _json_loads(m["measured_vs_unknown_json"], {}),
            "raw_observations": _json_loads(m["raw_observations_json"], []),
            "summary": m["summary"], "smallest_discriminating_check": m["smallest_discriminating_check"],
            "updated_at": m["updated_at"],
        }
        for m in meters
    ]
    meter_by_status = {}
    for m in meter_items:
        meter_by_status[m["measurement_status"]] = meter_by_status.get(m["measurement_status"], 0) + 1

    nudge_items = [
        {
            "id": n["id"], "division": n["division"], "seat": n["seat"], "shape_kind": n["shape_kind"],
            "status": n["status"], "target_agent": n["target_agent"], "delivery_mode": n["delivery_mode"],
            "woke_seat": bool(n["woke_seat"]), "sleep_session_id": n["sleep_session_id"],
            "summary": n["summary"], "smallest_discriminating_check": n["smallest_discriminating_check"],
            "measured_vs_unknown": _json_loads(n["measured_vs_unknown_json"], {}),
            "raw_observations": _json_loads(n["raw_observations_json"], []),
            "later_outcome_ref": n["later_outcome_ref"],
            "later_outcome": _json_loads(n["later_outcome_json"], {}),
            "note": n["note"], "created_at": n["created_at"], "updated_at": n["updated_at"],
        }
        for n in nudges
    ]

    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "config": cfg,
        "pairing_schema": dict(PAIRING_SCHEMA),
        "boundaries": dict(BOUNDARIES),
        "seats": seats,
        "meter_state": {
            "count": len(meter_items),
            "active_signals": sum(1 for m in meter_items if m["signal_active"]),
            "by_measurement_status": meter_by_status,
            "items": meter_items,
        },
        "nudge_state": {
            "open_count": all_nudge_counts.get("OPEN", 0),
            "by_status": all_nudge_counts,
            "items": nudge_items,
        },
        "evidence": evidence,
        "sleep_sessions": [
            {
                "id": s["id"], "state": s["state"], "trigger_mode": s["trigger_mode"],
                "tz": s["tz"] if "tz" in s.keys() and s["tz"] else DEFAULT_SLEEP_TZ,
                "window_local": s["window_local"] if "window_local" in s.keys() else "",
                "started_at": s["started_at"], "scheduled_revert_at": s["scheduled_revert_at"],
                "reverted_at": s["reverted_at"], "revert_reason": s["revert_reason"],
                "nudges_emitted": int(s["nudges_emitted"] or 0), "max_nudges": int(s["max_nudges"] or 0),
                "review_tokens_used": int(s["review_tokens_used"] or 0), "max_review_tokens": int(s["max_review_tokens"] or 0),
                "local_jobs_used": int(s["local_jobs_used"] or 0), "max_local_jobs": int(s["max_local_jobs"] or 0),
                "wakeup_brief": _json_loads(s["wakeup_brief_json"], {}),
                "raw_observation_ledger": _json_loads(s["raw_observation_ledger_json"], []),
            }
            for s in sessions
        ],
    }
