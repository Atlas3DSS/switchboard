"""Paired/Trio Blind Neutral + Tenth-Man + Independent-Auditor Reviewer (`sb_blind_review_v1`).

Deterministic, opt-in (default OFF everywhere), strictly read-only three-identity review engine
triggered on Switchboard's existing `league.tick()` loop (zero new timers, zero auto-action):

1. Three distinct identities & fresh isolated contexts per review (`auditor != reviewer != author`,
   and all three distinct from source producers / project agents):
   - Leg A (`neutral_author`): independent recommendation + cheapest falsifier + flip condition +
     missing critical fields on an anonymized frozen snapshot (ZERO "10th man" / contrarian /
     incumbent / champion / favorite framing).
   - Leg B (`tenth_man_reviewer`): explicit Tenth Man reviewer ("find what we might miss"),
     triggered on the existing tick at `>= 600s` after Leg A commit on the EXACT SAME immutable
     frozen snapshot with an INDEPENDENT randomized label permutation; strictly blind to Leg A
     and team stance; explicitly permitted to AGREE / ABSTAIN / REFRAME_BOTH_INVALID.
   - Leg C (`independent_auditor`): TWO-PHASE commit-before-audit:
     * Phase C1 (`auditor_precheck`): commits its own independent evidence check against ONLY the
       exact same frozen snapshot (with a third independent label permutation, strictly blind to
       both A and B) BEFORE seeing A or B.
     * Phase C2 (`auditor_cross_audit`): ONLY AFTER A, B, and C1 have ALL committed immutable
       hashes, audits A & B against the frozen facts/receipts/outcomes.
2. Strict completion invariant: a single leg, two legs, reused role/identity, missing or invalid
   output, timeout, leak block, or cancellation NEVER completes or reveals (stays INCOMPLETE_UNSCORED
   or CANCELLED).
3. Overlapping rotation handoff: carries forward the previous full interval PLUS its start checkpoint
   using immutable `obs_id` deduplication (zero doubled witness counts, zero predecessor stance or
   rationale, strict scope continuity).
4. Reversal latching, material-delta cadence, reserve-slot protection, & opt-in `[U]` diagnostic cue:
   - Tiny `<= material_delta_floor` deltas do NOT reset plateau cadence.
   - Unseen reversals latch across rebounds and cap exhaustion (explicit `missed_due_to_cap` audit).
   - Daily cap supports explicit complete-review units (`max_reviews_per_24h`, 3 legs/review) while
     defaulting to conservative `max_runs_per_24h=4` without silently inflating budget; reserves at
     least 1 complete review slot for sign/decision transitions when configured.
   - Opt-in `[U]` provisional reversal diagnostic cue (default OFF) explicitly labels `PROVISIONAL`,
     never infers trust from `[U]`, and never bypasses authorization/promotion gates.
"""
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from . import discovery, hosts, provider_ban
from .store import epoch, iso_from_epoch, new_id, now

SCHEMA_VERSION = "sb_blind_review_v1"
LEGS_PER_REVIEW = 3
CALLS_PER_REVIEW = 4  # Leg A + Leg B + Leg C1 (blind pre-check) + Leg C2 (post-commit cross-audit)

ROLE_MODES = ("neutral_author", "tenth_man_reviewer", "independent_auditor")
TRIO_ACTIVE_STATES = (
    "A_RUNNING",
    "A_COMMITTED_WAITING_B",
    "B_RUNNING",
    "AB_COMMITTED_WAITING_C",
    "C_PRECHECK_RUNNING",
    "C_AUDIT_RUNNING",
)
TRIO_TERMINAL_STATES = (
    "COMPLETED_REVEALED",
    "INCOMPLETE_UNSCORED",
    "CANCELLED",
    "LEAK_BLOCKED",
)

LEG_A_CHOICES_SPECIAL = ("ABSTAIN", "REFRAME_BOTH_INVALID")
AUDITOR_EVIDENCE_QUALITIES = ("strong", "mixed", "weak", "insufficient")
AUDITOR_VERDICTS = (
    "CONSISTENT_NEEDS_OUTCOME",
    "MATERIAL_DISCREPANCY",
    "EVIDENCE_INSUFFICIENT",
    "REFRAME_REQUIRED",
)

DEFAULTS = {
    "enabled": False,
    "min_interval_hours": 2.0,
    "base_interval_hours": 6.0,
    "max_interval_hours": 24.0,
    "events_fast_threshold": 4,
    "material_delta_floor": 1.0,
    "leg_b_delay_seconds": 600,
    "leg_expiry_seconds": 1800,
    "max_runs_per_24h": 4,          # Conservative raw leg cap (1 trio/24h unless owner raises via max_reviews_per_24h)
    "max_reviews_per_24h": None,    # Optional owner-configured cap in COMPLETE 3-role reviews (e.g. 2 = 6 leg slots)
    "reserve_reversal_reviews": 1,  # Preserve >=1 review slot for sign/decision transitions when cap >= 2
    "overlap_window_enabled": True,
    "provisional_u_trigger_enabled": False,
    "provisional_grace_seconds": 300,
    "timeout_seconds": 180,
    "max_packet_bytes": 16384,
    "max_output_bytes": 8192,
    "max_options": 6,
    "providers": ["antigravity", "codex"],
    "cross_provider_preferred": True,
    "divisions": [],
}

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "legs_per_review": LEGS_PER_REVIEW,
    "calls_per_review": CALLS_PER_REVIEW,
    "roles": list(ROLE_MODES),
    "auditor_ne_reviewer_ne_author": True,
    "separate_from_source_producer": True,
    "review_only": True,
    "permission_to_act": False,
    "automatic_override": False,
    "auto_launch": False,
    "veto": False,
    "spend_authority": False,
    "publication": False,
    "majority_vote_truth": False,
    "disagreement_grants_authority": False,
    "adjudicated_by": "later_independent_outcome",
    "default_enabled": False,
}

# Strict minimal environment allowlist for sealed blind reviewer subprocesses.
_ENV_ALLOWLIST = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "USER", "LOGNAME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
)
_FORBIDDEN_ENV_PREFIXES = (
    "SB_", "SWITCHBOARD_", "TMUX", "CLAUDE", "ANTHROPIC",
    "OPENAI_", "GEMINI_", "GOOGLE_", "HF_", "HUGGINGFACE",
    "GITHUB_", "GH_", "VAST", "SSH_", "DISPLAY", "WAYLAND_",
    "XDG_CURRENT_DESKTOP", "DBUS_",
)

_CONTAMINATED_SESSION_ARTIFACTS = (
    "GEMINI.md", "AGENTS.md", "history.jsonl", "conversation_summaries.db",
    "brain", "conversations", "sessions", "skills", "memories", "config",
    "state_5.sqlite", "thread_history_1.sqlite", "annotations", "implicit",
)

# Built-in leak scanner regexes (applied recursively across every string in packet + prompt).
_LEAK_PATH_RX = re.compile(r"(?:/home/|/Users/|[A-Za-z]:\\Users\\|~/\.)", re.I)
_LEAK_STANCE_LORE_RX = re.compile(
    r"\b(?:trusted_champion|champion|incumbent|favou?rite|team\s+prefers|our\s+pick|"
    r"ranked\s*#\s*\d|rank\s*#\s*\d|brine|nogood|no-good|"
    r"switchboard|sb\s+league)\b",
    re.I,
)
_LEAK_CROSS_LEG_RX = re.compile(
    r"\b(?:leg\s*a|leg_a|leg\s*b|leg_b|neutral_author|tenth_man_reviewer|"
    r"author_choice|reviewer_choice|predecessor_choice|previous_verdict)\b",
    re.I,
)
_LEAK_NEUTRAL_FRAMING_RX = re.compile(
    r"\b(?:tenth\s+man|10th\s+man|contrarian|devil'?s?\s+advocate|forced\s+dissent|dissent)\b",
    re.I,
)

# Live background worker threads for non-blocking hub ticks (keyed by trio_id).
_INFLIGHT_LOCK = threading.RLock()
_INFLIGHT_THREADS = {}  # trio_id -> threading.Thread

SCHEMA = """
CREATE TABLE IF NOT EXISTS blind_review_config (
  project TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  min_interval_hours REAL NOT NULL DEFAULT 2.0,
  base_interval_hours REAL NOT NULL DEFAULT 6.0,
  max_interval_hours REAL NOT NULL DEFAULT 24.0,
  events_fast_threshold INTEGER NOT NULL DEFAULT 4,
  material_delta_floor REAL NOT NULL DEFAULT 1.0,
  leg_b_delay_seconds INTEGER NOT NULL DEFAULT 600,
  leg_expiry_seconds INTEGER NOT NULL DEFAULT 1800,
  max_runs_per_24h INTEGER NOT NULL DEFAULT 4,
  max_reviews_per_24h INTEGER,
  reserve_reversal_reviews INTEGER NOT NULL DEFAULT 1,
  overlap_window_enabled INTEGER NOT NULL DEFAULT 1,
  provisional_u_trigger_enabled INTEGER NOT NULL DEFAULT 0,
  provisional_grace_seconds INTEGER NOT NULL DEFAULT 300,
  timeout_seconds INTEGER NOT NULL DEFAULT 180,
  max_packet_bytes INTEGER NOT NULL DEFAULT 16384,
  max_output_bytes INTEGER NOT NULL DEFAULT 8192,
  max_options INTEGER NOT NULL DEFAULT 6,
  providers_json TEXT NOT NULL DEFAULT '["antigravity","codex"]',
  cross_provider_preferred INTEGER NOT NULL DEFAULT 1,
  divisions_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner'
);

CREATE TABLE IF NOT EXISTS blind_review_trios (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  state TEXT NOT NULL,
  trigger_kind TEXT NOT NULL DEFAULT 'cadence',
  trigger_reason TEXT NOT NULL DEFAULT '',
  provisional INTEGER NOT NULL DEFAULT 0,
  movement_count INTEGER NOT NULL DEFAULT 0,
  effective_interval_h REAL NOT NULL DEFAULT 6.0,
  state_fingerprint TEXT NOT NULL DEFAULT '',
  scope_key TEXT NOT NULL DEFAULT '',
  snapshot_sha256 TEXT NOT NULL DEFAULT '',
  frozen_snapshot_json TEXT NOT NULL DEFAULT '{}',
  interval_observations_json TEXT NOT NULL DEFAULT '[]',
  source_producers_json TEXT NOT NULL DEFAULT '[]',
  incumbent_ref_hidden TEXT NOT NULL DEFAULT '',
  reserved_legs INTEGER NOT NULL DEFAULT 3,
  leg_a_id TEXT NOT NULL DEFAULT '',
  leg_b_id TEXT NOT NULL DEFAULT '',
  leg_c_id TEXT NOT NULL DEFAULT '',
  leg_b_due_at TEXT NOT NULL DEFAULT '',
  temporal_skew_s REAL,
  latched_reversal_ids_json TEXT NOT NULL DEFAULT '[]',
  reveal_json TEXT NOT NULL DEFAULT '{}',
  comparison_outcome TEXT NOT NULL DEFAULT 'UNSCORED',
  revealed_at TEXT NOT NULL DEFAULT '',
  cancel_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS blind_review_trios_proj_state
  ON blind_review_trios(project, state, created_at);

CREATE TABLE IF NOT EXISTS blind_review_legs (
  id TEXT PRIMARY KEY,
  trio_id TEXT NOT NULL,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  leg TEXT NOT NULL,
  role_mode TEXT NOT NULL,
  identity_id TEXT NOT NULL,
  state TEXT NOT NULL,
  packet_sha256 TEXT NOT NULL DEFAULT '',
  packet_json TEXT NOT NULL DEFAULT '{}',
  seal_map_json TEXT NOT NULL DEFAULT '{}',
  pre_audit_packet_sha256 TEXT NOT NULL DEFAULT '',
  pre_audit_commit_sha256 TEXT NOT NULL DEFAULT '',
  pre_audit_commit_json TEXT NOT NULL DEFAULT '{}',
  pre_audit_committed_at TEXT NOT NULL DEFAULT '',
  audit_started_at TEXT NOT NULL DEFAULT '',
  commit_sha256 TEXT NOT NULL DEFAULT '',
  commit_json TEXT NOT NULL DEFAULT '{}',
  committed_at TEXT NOT NULL DEFAULT '',
  unsealed_choice TEXT NOT NULL DEFAULT '',
  leg_outcome TEXT NOT NULL DEFAULT 'UNSCORED',
  revealed_at TEXT NOT NULL DEFAULT '',
  isolation_audit_json TEXT NOT NULL DEFAULT '{}',
  provider TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  account TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL DEFAULT '',
  elapsed_s REAL,
  llm_calls INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(trio_id, leg)
);
CREATE INDEX IF NOT EXISTS blind_review_legs_trio ON blind_review_legs(trio_id, leg);

CREATE TABLE IF NOT EXISTS blind_review_rotations (
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  scope_key TEXT NOT NULL DEFAULT '',
  prev_interval_start_at TEXT NOT NULL DEFAULT '',
  prev_interval_end_at TEXT NOT NULL DEFAULT '',
  prev_start_checkpoint_json TEXT NOT NULL DEFAULT '[]',
  prev_observations_json TEXT NOT NULL DEFAULT '[]',
  last_revealed_trio_id TEXT NOT NULL DEFAULT '',
  last_revealed_fingerprint TEXT NOT NULL DEFAULT '',
  last_material_values_json TEXT NOT NULL DEFAULT '{}',
  last_material_at TEXT NOT NULL DEFAULT '',
  latched_reversals_json TEXT NOT NULL DEFAULT '[]',
  seen_reversal_fps_json TEXT NOT NULL DEFAULT '[]',
  missed_due_to_cap_count INTEGER NOT NULL DEFAULT 0,
  missed_due_to_cap_log_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (project, division)
);

CREATE TABLE IF NOT EXISTS blind_review_events (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '',
  trio_id TEXT NOT NULL DEFAULT '',
  leg_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS blind_review_events_proj ON blind_review_events(project, created_at);
"""


def _json_loads(s, default):
    if isinstance(s, (dict, list)):
        return s
    try:
        v = json.loads(s or "")
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _canon_json(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_obj(obj):
    return hashlib.sha256(_canon_json(obj).encode("utf-8")).hexdigest()


def _sha256_str(s):
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


def _opt_float(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def ensure_schema(store):
    """Idempotently create Switchboard blind review tables."""
    with store.lock:
        store.db.executescript(SCHEMA)


def _log_event(store, project, kind, *, division="", trio_id="", leg_id="", detail=None, ts=None):
    store.x(
        "INSERT INTO blind_review_events(id,project,division,trio_id,leg_id,kind,detail_json,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (new_id("brev"), project, division or "", trio_id or "", leg_id or "",
         kind, json.dumps(detail or {}, ensure_ascii=False, default=str), ts or now()),
    )


# ---------- Config & Budget Accounting ----------

def _effective_budget(cfg):
    """Compute effective 24h leg/review budget honestly without silently inflating raw leg cap."""
    raw_legs = max(0, int(cfg.get("max_runs_per_24h") if cfg.get("max_runs_per_24h") is not None else 4))
    max_rev = cfg.get("max_reviews_per_24h")
    if max_rev is not None:
        max_rev = max(0, int(max_rev))
        eff_legs = max_rev * LEGS_PER_REVIEW
        eff_reviews = max_rev
        unit_mode = "complete_reviews"
    else:
        eff_legs = raw_legs
        eff_reviews = raw_legs // LEGS_PER_REVIEW
        unit_mode = "raw_legs"

    reserve_cfg = max(0, int(cfg.get("reserve_reversal_reviews") if cfg.get("reserve_reversal_reviews") is not None else 1))
    # Only enforce routine reserve subtraction when cap >= 2; when cap == 1 flag clearly so owner sees exact capacity!
    reserve_active = min(reserve_cfg, max(0, eff_reviews - 1)) if eff_reviews >= 2 else 0
    routine_reviews_cap = max(0, eff_reviews - reserve_active)
    warning = ""
    if unit_mode == "raw_legs" and raw_legs < 2 * LEGS_PER_REVIEW:
        warning = (
            f"raw max_runs_per_24h={raw_legs} fits only {eff_reviews} complete 3-role review(s)/24h "
            f"(3 legs/review; 4 LLM calls/review with C1+C2). Set --max-reviews-24h 2 (=6 leg slots) "
            f"explicitly to allow 1 routine + 1 reversal-reserved trio/24h."
        )
    return {
        "unit_mode": unit_mode,
        "max_runs_per_24h": raw_legs,
        "max_reviews_per_24h": max_rev,
        "legs_per_review": LEGS_PER_REVIEW,
        "calls_per_review": CALLS_PER_REVIEW,
        "effective_leg_cap_24h": eff_legs,
        "effective_reviews_cap_24h": eff_reviews,
        "reserve_reversal_reviews_configured": reserve_cfg,
        "reserve_reversal_reviews_effective": reserve_active,
        "routine_reviews_cap_24h": routine_reviews_cap,
        "capacity_warning": warning,
    }


def _cfg_view(row, project):
    if not row:
        c = dict(DEFAULTS)
        c["project"] = project
        c["configured"] = False
        c["updated_at"] = ""
        c["actor"] = ""
    else:
        c = {
            "project": project,
            "configured": True,
            "enabled": bool(row["enabled"]),
            "min_interval_hours": float(row["min_interval_hours"]),
            "base_interval_hours": float(row["base_interval_hours"]),
            "max_interval_hours": float(row["max_interval_hours"]),
            "events_fast_threshold": int(row["events_fast_threshold"]),
            "material_delta_floor": float(row["material_delta_floor"]),
            "leg_b_delay_seconds": int(row["leg_b_delay_seconds"]),
            "leg_expiry_seconds": int(row["leg_expiry_seconds"]),
            "max_runs_per_24h": int(row["max_runs_per_24h"]),
            "max_reviews_per_24h": (int(row["max_reviews_per_24h"]) if row["max_reviews_per_24h"] is not None else None),
            "reserve_reversal_reviews": int(row["reserve_reversal_reviews"]),
            "overlap_window_enabled": bool(row["overlap_window_enabled"]),
            "provisional_u_trigger_enabled": bool(row["provisional_u_trigger_enabled"]),
            "provisional_grace_seconds": int(row["provisional_grace_seconds"]),
            "timeout_seconds": int(row["timeout_seconds"]),
            "max_packet_bytes": int(row["max_packet_bytes"]),
            "max_output_bytes": int(row["max_output_bytes"]),
            "max_options": int(row["max_options"]),
            "providers": _json_loads(row["providers_json"], list(DEFAULTS["providers"])),
            "cross_provider_preferred": bool(row["cross_provider_preferred"]),
            "divisions": _json_loads(row["divisions_json"], []),
            "updated_at": row["updated_at"] or "",
            "actor": row["actor"] or "",
        }
    c["budget"] = _effective_budget(c)
    return c


def get_config(store, project):
    """Return project blind review configuration (default OFF when unconfigured)."""
    ensure_schema(store)
    row = store.one("SELECT * FROM blind_review_config WHERE project=?", (project,))
    return _cfg_view(row, project)


def set_config(store, project, body, *, actor="owner"):
    """Update project-scoped blind review configuration with fail-closed validation."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("config body must be a JSON object")
    cur = get_config(store, project)
    enabled = bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else cur["enabled"]
    min_h = float(body["min_interval_hours"]) if body.get("min_interval_hours") is not None else cur["min_interval_hours"]
    base_h = float(body["base_interval_hours"]) if body.get("base_interval_hours") is not None else cur["base_interval_hours"]
    max_h = float(body["max_interval_hours"]) if body.get("max_interval_hours") is not None else cur["max_interval_hours"]
    if not (0.25 <= min_h <= base_h <= max_h <= 168.0):
        raise ValueError("intervals must satisfy 0.25 <= min_interval_hours <= base_interval_hours <= max_interval_hours <= 168")

    fast_thr = int(body["events_fast_threshold"]) if body.get("events_fast_threshold") is not None else cur["events_fast_threshold"]
    if not (1 <= fast_thr <= 100):
        raise ValueError("events_fast_threshold must be in [1, 100]")

    mat_floor = float(body["material_delta_floor"]) if body.get("material_delta_floor") is not None else cur["material_delta_floor"]
    if not (math.isfinite(mat_floor) and mat_floor > 0.0):
        raise ValueError("material_delta_floor must be finite and > 0")

    delay_s = int(body["leg_b_delay_seconds"]) if body.get("leg_b_delay_seconds") is not None else cur["leg_b_delay_seconds"]
    if not (600 <= delay_s <= 7200):
        raise ValueError("leg_b_delay_seconds must be in [600, 7200] (minimum 600s temporal dislocation)")

    expiry_s = int(body["leg_expiry_seconds"]) if body.get("leg_expiry_seconds") is not None else cur["leg_expiry_seconds"]
    if not (300 <= expiry_s <= 14400):
        raise ValueError("leg_expiry_seconds must be in [300, 14400]")

    max_runs = int(body["max_runs_per_24h"]) if body.get("max_runs_per_24h") is not None else cur["max_runs_per_24h"]
    if not (0 <= max_runs <= 24):
        raise ValueError("max_runs_per_24h must be in [0, 24]")

    if "max_reviews_per_24h" in body:
        mr = body["max_reviews_per_24h"]
        if mr is None or mr == "":
            max_rev = None
        else:
            max_rev = int(mr)
            if not (0 <= max_rev <= 8):
                raise ValueError("max_reviews_per_24h must be in [0, 8]")
    else:
        max_rev = cur["max_reviews_per_24h"]

    res_rev = int(body["reserve_reversal_reviews"]) if body.get("reserve_reversal_reviews") is not None else cur["reserve_reversal_reviews"]
    if not (0 <= res_rev <= 4):
        raise ValueError("reserve_reversal_reviews must be in [0, 4]")

    overlap_on = bool(body["overlap_window_enabled"]) if body.get("overlap_window_enabled") is not None else cur["overlap_window_enabled"]
    prov_u = bool(body["provisional_u_trigger_enabled"]) if body.get("provisional_u_trigger_enabled") is not None else cur["provisional_u_trigger_enabled"]
    prov_grace = int(body["provisional_grace_seconds"]) if body.get("provisional_grace_seconds") is not None else cur["provisional_grace_seconds"]
    if not (0 <= prov_grace <= 86400):
        raise ValueError("provisional_grace_seconds must be in [0, 86400]")

    timeout_s = int(body["timeout_seconds"]) if body.get("timeout_seconds") is not None else cur["timeout_seconds"]
    if not (30 <= timeout_s <= 600):
        raise ValueError("timeout_seconds must be in [30, 600]")

    max_pkt = int(body["max_packet_bytes"]) if body.get("max_packet_bytes") is not None else cur["max_packet_bytes"]
    if not (2048 <= max_pkt <= 65536):
        raise ValueError("max_packet_bytes must be in [2048, 65536]")

    max_out = int(body["max_output_bytes"]) if body.get("max_output_bytes") is not None else cur["max_output_bytes"]
    if not (512 <= max_out <= 32768):
        raise ValueError("max_output_bytes must be in [512, 32768]")

    max_opt = int(body["max_options"]) if body.get("max_options") is not None else cur["max_options"]
    if not (2 <= max_opt <= 12):
        raise ValueError("max_options must be in [2, 12]")

    provs = body.get("providers")
    if provs is None:
        provs = list(cur["providers"])
    else:
        if isinstance(provs, str):
            provs = [p.strip().lower() for p in provs.split(",") if p.strip()]
        elif isinstance(provs, list):
            provs = [str(p).strip().lower() for p in provs if str(p).strip()]
        else:
            raise ValueError("providers must be a list of provider names")
        for p in provs:
            if p not in ("antigravity", "codex"):
                raise ValueError(f"unsupported blind review provider {p!r} (allowed: antigravity, codex)")
        if not provs:
            raise ValueError("at least one provider is required")

    cross_prov = bool(body["cross_provider_preferred"]) if body.get("cross_provider_preferred") is not None else cur["cross_provider_preferred"]
    divs = body.get("divisions")
    if divs is None:
        divs = list(cur["divisions"])
    else:
        if isinstance(divs, str):
            divs = [d.strip() for d in divs.split(",") if d.strip()]
        elif isinstance(divs, list):
            divs = [str(d).strip() for d in divs if str(d).strip()]
        else:
            raise ValueError("divisions must be a list of division slugs")

    ts = now()
    with store.tx():
        store.x(
            """INSERT INTO blind_review_config(
                 project, enabled, min_interval_hours, base_interval_hours, max_interval_hours,
                 events_fast_threshold, material_delta_floor, leg_b_delay_seconds, leg_expiry_seconds,
                 max_runs_per_24h, max_reviews_per_24h, reserve_reversal_reviews,
                 overlap_window_enabled, provisional_u_trigger_enabled, provisional_grace_seconds,
                 timeout_seconds, max_packet_bytes, max_output_bytes, max_options,
                 providers_json, cross_provider_preferred, divisions_json, updated_at, actor
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project) DO UPDATE SET
                 enabled=excluded.enabled,
                 min_interval_hours=excluded.min_interval_hours,
                 base_interval_hours=excluded.base_interval_hours,
                 max_interval_hours=excluded.max_interval_hours,
                 events_fast_threshold=excluded.events_fast_threshold,
                 material_delta_floor=excluded.material_delta_floor,
                 leg_b_delay_seconds=excluded.leg_b_delay_seconds,
                 leg_expiry_seconds=excluded.leg_expiry_seconds,
                 max_runs_per_24h=excluded.max_runs_per_24h,
                 max_reviews_per_24h=excluded.max_reviews_per_24h,
                 reserve_reversal_reviews=excluded.reserve_reversal_reviews,
                 overlap_window_enabled=excluded.overlap_window_enabled,
                 provisional_u_trigger_enabled=excluded.provisional_u_trigger_enabled,
                 provisional_grace_seconds=excluded.provisional_grace_seconds,
                 timeout_seconds=excluded.timeout_seconds,
                 max_packet_bytes=excluded.max_packet_bytes,
                 max_output_bytes=excluded.max_output_bytes,
                 max_options=excluded.max_options,
                 providers_json=excluded.providers_json,
                 cross_provider_preferred=excluded.cross_provider_preferred,
                 divisions_json=excluded.divisions_json,
                 updated_at=excluded.updated_at,
                 actor=excluded.actor""",
            (project, int(enabled), min_h, base_h, max_h, fast_thr, mat_floor,
             delay_s, expiry_s, max_runs, max_rev, res_rev, int(overlap_on),
             int(prov_u), prov_grace, timeout_s, max_pkt, max_out, max_opt,
             json.dumps(provs), int(cross_prov), json.dumps(divs), ts, actor),
        )
        _log_event(store, project, "config_set", detail={
            "enabled": enabled, "max_runs_per_24h": max_runs, "max_reviews_per_24h": max_rev,
            "reserve_reversal_reviews": res_rev, "leg_b_delay_seconds": delay_s,
            "provisional_u_trigger_enabled": prov_u, "actor": actor,
        }, ts=ts)
    return get_config(store, project)


def budget_usage_24h(store, project, cfg, *, now_ep=None):
    """Count trailing-24h leg & complete-review usage (upfront 3-leg reservation on active trios)."""
    now_ep = time.time() if now_ep is None else float(now_ep)
    since_iso = iso_from_epoch(now_ep - 86400.0)
    b = _effective_budget(cfg)
    trios = store.q(
        "SELECT id, state, trigger_kind, reserved_legs, created_at FROM blind_review_trios "
        "WHERE project=? AND created_at >= ? ORDER BY created_at ASC",
        (project, since_iso),
    )
    legs_used = 0
    reviews_started = 0
    routine_reviews_started = 0
    reversal_reviews_started = 0
    active_trio_ids = []
    for t in trios:
        st = t["state"]
        if st == "LEAK_BLOCKED":
            # Blocked before spawning any leg; consumes 0 LLM leg budget.
            continue
        if st in TRIO_ACTIVE_STATES:
            active_trio_ids.append(t["id"])
            legs_used += int(t["reserved_legs"] or LEGS_PER_REVIEW)
            reviews_started += 1
        elif st == "COMPLETED_REVEALED":
            legs_used += LEGS_PER_REVIEW
            reviews_started += 1
        else:
            # CANCELLED / INCOMPLETE_UNSCORED: count actual spawned legs so aborted runs cannot silently burn cap.
            cnt_row = store.one(
                "SELECT COUNT(*) AS n FROM blind_review_legs WHERE trio_id=? AND started_at != ''",
                (t["id"],),
            )
            spawned = int((cnt_row or {}).get("n") or 0)
            legs_used += spawned
            if spawned > 0:
                reviews_started += 1
        if st != "LEAK_BLOCKED" and (st in TRIO_ACTIVE_STATES or st == "COMPLETED_REVEALED"):
            if (t.get("trigger_kind") or "cadence") in ("reversal", "provisional_u_reversal"):
                reversal_reviews_started += 1
            else:
                routine_reviews_started += 1

    eff_leg_cap = b["effective_leg_cap_24h"]
    eff_rev_cap = b["effective_reviews_cap_24h"]
    legs_remaining = max(0, eff_leg_cap - legs_used)
    reviews_remaining = legs_remaining // LEGS_PER_REVIEW
    can_start_reversal = (not active_trio_ids) and (legs_used + LEGS_PER_REVIEW <= eff_leg_cap)
    # Routine reviews MUST leave reserve_reversal_reviews_effective untouched for a later sign/decision flip!
    min_legs_to_keep_for_reversal = b["reserve_reversal_reviews_effective"] * LEGS_PER_REVIEW
    can_start_routine = (
        (not active_trio_ids)
        and (legs_used + LEGS_PER_REVIEW <= eff_leg_cap)
        and ((eff_leg_cap - (legs_used + LEGS_PER_REVIEW)) >= min_legs_to_keep_for_reversal)
        and (routine_reviews_started < b["routine_reviews_cap_24h"])
    )
    return {
        **b,
        "legs_used_24h": legs_used,
        "legs_remaining_24h": legs_remaining,
        "reviews_started_24h": reviews_started,
        "routine_reviews_started_24h": routine_reviews_started,
        "reversal_reviews_started_24h": reversal_reviews_started,
        "reviews_remaining_24h": reviews_remaining,
        "active_trio_ids": active_trio_ids,
        "can_start_routine": can_start_routine,
        "can_start_reversal": can_start_reversal,
    }


# ---------- Sanitized Frozen Snapshot, Overlapping Rotation, Reversals & Leak Scanner ----------

def _entry_observation_status(row, sec):
    """Explicitly classify observation status: observed | measured_zero | silence | invalid | missing."""
    explicit = str(sec.get("observation_status") or "").strip().lower()
    if explicit in ("observed", "measured_zero", "silence", "invalid", "missing"):
        return explicit
    val = _opt_float(row.get("primary_value"))
    if val is None:
        if sec.get("timed_out") or sec.get("silent") or row.get("belnap") == "U":
            return "silence" if (sec.get("timed_out") or sec.get("silent")) else "missing"
        return "invalid" if row.get("belnap") == "F" else "missing"
    if val == 0.0:
        return "measured_zero"
    return "observed"


def _extract_cost_struct(row, sec, default_unit):
    """Extract explicit gross / overhead / paid / unit / unknown_fields without inferring missing numbers."""
    gross = _opt_float(sec.get("gross_cost", sec.get("raw_value", sec.get("raw_bytes"))))
    overhead = _opt_float(sec.get("overhead_cost", sec.get("rent", sec.get("index_overhead"))))
    paid = _opt_float(sec.get("paid_cost", sec.get("paid_value", sec.get("net_value"))))
    unit = str(sec.get("cost_unit") or sec.get("metric_unit") or default_unit or "").strip()
    unknown = []
    if gross is None:
        unknown.append("gross_cost")
    if overhead is None:
        unknown.append("overhead_cost")
    if paid is None:
        unknown.append("paid_cost")
    if not unit:
        unknown.append("unit")
    return {
        "gross": gross,
        "overhead": overhead,
        "paid": paid,
        "unit": unit or "unspecified",
        "unknown_fields": unknown,
    }


def _extract_paired_metrics(row, sec):
    """Extract strictly numeric/boolean structured fields (never free-form lore or paths)."""
    out = {}
    val = _opt_float(row.get("primary_value"))
    if val is not None:
        out["primary_value"] = val
    for k in ("raw_delta", "paid_delta", "net_delta", "error_rate", "max_err", "latency_ms",
              "eval_count", "sample_size", "step", "horizon", "scale"):
        fv = _opt_float(sec.get(k))
        if fv is not None:
            out[k] = fv
    for k in ("parity_ok", "decode_ok", "roundtrip_ok", "full_scoped_comparison"):
        if isinstance(sec.get(k), bool):
            out[k] = sec[k]
    return out


def _sanitize_neutral_unit(raw_unit):
    """Return a clean metric unit label free of paths or forbidden lore tokens."""
    u = str(raw_unit or "").strip()[:64]
    if not u or _LEAK_PATH_RX.search(u) or _LEAK_STANCE_LORE_RX.search(u):
        return "metric_units"
    return u


def _make_obs_id(project, division, entry_id, receipt_sha, job_id, attest_id, val, paid, observed_at, scope_key):
    raw = f"{project}|{division}|{entry_id}|{receipt_sha}|{job_id}|{attest_id}|{val}|{paid}|{observed_at}|{scope_key}"
    return "obs-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _provenance_key(row):
    """Distinct provenance identity for checkpoint validation (receipt_sha256 > attest_id > job_id > entry_id)."""
    rsha = (row.get("receipt_sha256") or "").strip().lower()
    if rsha:
        return f"sha:{rsha}"
    att = (row.get("attest_id") or "").strip().lower()
    if att:
        return f"att:{att}"
    jid = (row.get("job_id") or "").strip().lower()
    if jid:
        return f"job:{jid}"
    return f"entry:{(row.get('id') or '').strip().lower()}"


def _rotation_row(store, project, division):
    r = store.one("SELECT * FROM blind_review_rotations WHERE project=? AND division=?", (project, division))
    if not r:
        return {
            "project": project,
            "division": division,
            "scope_key": "",
            "prev_interval_start_at": "",
            "prev_interval_end_at": "",
            "prev_start_checkpoint": [],
            "prev_observations": [],
            "last_revealed_trio_id": "",
            "last_revealed_fingerprint": "",
            "last_material_values": {},
            "last_material_at": "",
            "latched_reversals": [],
            "seen_reversal_fps": [],
            "missed_due_to_cap_count": 0,
            "missed_due_to_cap_log": [],
            "updated_at": "",
        }
    return {
        "project": project,
        "division": division,
        "scope_key": r["scope_key"] or "",
        "prev_interval_start_at": r["prev_interval_start_at"] or "",
        "prev_interval_end_at": r["prev_interval_end_at"] or "",
        "prev_start_checkpoint": _json_loads(r["prev_start_checkpoint_json"], []),
        "prev_observations": _json_loads(r["prev_observations_json"], []),
        "last_revealed_trio_id": r["last_revealed_trio_id"] or "",
        "last_revealed_fingerprint": r["last_revealed_fingerprint"] or "",
        "last_material_values": _json_loads(r["last_material_values_json"], {}),
        "last_material_at": r["last_material_at"] or "",
        "latched_reversals": _json_loads(r["latched_reversals_json"], []),
        "seen_reversal_fps": _json_loads(r["seen_reversal_fps_json"], []),
        "missed_due_to_cap_count": int(r["missed_due_to_cap_count"] or 0),
        "missed_due_to_cap_log": _json_loads(r["missed_due_to_cap_log_json"], []),
        "updated_at": r["updated_at"] or "",
    }


def _save_rotation_row(store, rot, *, ts=None):
    store.x(
        """INSERT INTO blind_review_rotations(
             project, division, scope_key, prev_interval_start_at, prev_interval_end_at,
             prev_start_checkpoint_json, prev_observations_json,
             last_revealed_trio_id, last_revealed_fingerprint,
             last_material_values_json, last_material_at,
             latched_reversals_json, seen_reversal_fps_json,
             missed_due_to_cap_count, missed_due_to_cap_log_json, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(project, division) DO UPDATE SET
             scope_key=excluded.scope_key,
             prev_interval_start_at=excluded.prev_interval_start_at,
             prev_interval_end_at=excluded.prev_interval_end_at,
             prev_start_checkpoint_json=excluded.prev_start_checkpoint_json,
             prev_observations_json=excluded.prev_observations_json,
             last_revealed_trio_id=excluded.last_revealed_trio_id,
             last_revealed_fingerprint=excluded.last_revealed_fingerprint,
             last_material_values_json=excluded.last_material_values_json,
             last_material_at=excluded.last_material_at,
             latched_reversals_json=excluded.latched_reversals_json,
             seen_reversal_fps_json=excluded.seen_reversal_fps_json,
             missed_due_to_cap_count=excluded.missed_due_to_cap_count,
             missed_due_to_cap_log_json=excluded.missed_due_to_cap_log_json,
             updated_at=excluded.updated_at""",
        (
            rot["project"], rot["division"], rot["scope_key"],
            rot["prev_interval_start_at"], rot["prev_interval_end_at"],
            json.dumps(rot["prev_start_checkpoint"], ensure_ascii=False),
            json.dumps(rot["prev_observations"], ensure_ascii=False),
            rot["last_revealed_trio_id"], rot["last_revealed_fingerprint"],
            json.dumps(rot["last_material_values"], ensure_ascii=False),
            rot["last_material_at"],
            json.dumps(rot["latched_reversals"], ensure_ascii=False),
            json.dumps(rot["seen_reversal_fps"], ensure_ascii=False),
            int(rot["missed_due_to_cap_count"]),
            json.dumps(rot["missed_due_to_cap_log"][-30:], ensure_ascii=False),
            ts or now(),
        ),
    )


def _better(val_a, val_b, direction):
    """Return signed margin (>0 means val_a beats val_b under direction 'min'|'max')."""
    if val_a is None or val_b is None:
        return None
    return (val_b - val_a) if direction == "min" else (val_a - val_b)


def _detect_reversals(observations, direction, material_delta_floor, *, include_provisional_u=False,
                      provisional_grace_s=300, now_ep=None):
    """Deterministically detect sign/leader reversals across matched observations (including overlap boundaries).

    Each observation dict must contain: obs_id, entry_id, observed_at, value, unit, regime,
    comparison_group, provenance_key, provisional (bool).
    Returns list of reversal event dicts (deduplicated by deterministic fingerprint).
    """
    now_ep = time.time() if now_ep is None else float(now_ep)
    # Partition by (comparison_group, unit, regime, is_provisional_bucket)
    by_group = {}
    for o in observations:
        val = _opt_float(o.get("value"))
        if val is None or not o.get("observed_at"):
            continue
        is_prov = bool(o.get("provisional"))
        if is_prov and not include_provisional_u:
            continue
        if is_prov:
            # Strict provenance & dating check for [U] provisional diagnostic cue
            if not o.get("provenance_key") or o["provenance_key"].startswith("entry:"):
                continue
        gkey = (o.get("comparison_group") or "default", (o.get("unit") or "").lower(), (o.get("regime") or "").lower(), is_prov)
        by_group.setdefault(gkey, []).append(o)

    reversals = []
    seen_fps = set()
    for (cgroup, unit, regime, is_prov), obs_list in sorted(by_group.items()):
        # Sort chronologically by observed_at then obs_id
        ordered = sorted(obs_list, key=lambda x: (epoch(x["observed_at"]) or 0.0, x["obs_id"]))
        # Track running latest value per entry_id, emitting leader-flip whenever a material reversal occurs
        latest = {}      # entry_id -> obs
        prev_leader = None
        prev_leader_obs = None
        prev_runner_obs = None
        for o in ordered:
            eid = o["entry_id"]
            latest[eid] = o
            if len(latest) < 2:
                continue
            # Rank all currently observed distinct candidates in this matched group
            ranked = sorted(
                latest.values(),
                key=lambda x: (x["value"] if direction == "min" else -x["value"], x["entry_id"]),
            )
            top, second = ranked[0], ranked[1]
            margin = _better(top["value"], second["value"], direction)
            if margin is None or not (margin > material_delta_floor):
                continue
            if prev_leader is None:
                prev_leader = top["entry_id"]
                prev_leader_obs = top
                prev_runner_obs = second
                continue
            if top["entry_id"] != prev_leader:
                # Reversal detected! For provisional [U], require distinct provenance & grace elapsed.
                if is_prov:
                    provs = {prev_leader_obs["provenance_key"], top["provenance_key"]}
                    if len(provs) < 2:
                        continue
                    obs_ep = epoch(o["observed_at"]) or 0.0
                    if (now_ep - obs_ep) < float(provisional_grace_s or 0):
                        continue
                fp = hashlib.sha256(
                    f"rev:v1:{cgroup}:{unit}:{regime}:{int(is_prov)}:{prev_leader}->{top['entry_id']}:{prev_leader_obs['obs_id']}:{top['obs_id']}".encode("utf-8")
                ).hexdigest()[:16]
                if fp not in seen_fps:
                    seen_fps.add(fp)
                    reversals.append({
                        "id": f"rev-{fp[:12]}",
                        "fingerprint": fp,
                        "comparison_group": cgroup,
                        "unit": unit,
                        "regime": regime,
                        "provisional": is_prov,
                        "trust_inferred_from_U": False,
                        "bypasses_promotion_gates": False,
                        "from_obs_id": prev_leader_obs["obs_id"],
                        "to_obs_id": top["obs_id"],
                        "observed_at": o["observed_at"],
                        "material_margin": round(float(margin), 6),
                        "crossed_boundary": bool(prev_leader_obs.get("window_role") in ("start_checkpoint", "carry_forward")
                                                 and top.get("window_role") == "current"),
                    })
                prev_leader = top["entry_id"]
                prev_leader_obs = top
                prev_runner_obs = second
    return reversals


def build_frozen_snapshot(store, project, division, cfg, *, now_ep=None, extra_options_for_test=None):
    """Build an immutable, strictly sanitized decision snapshot + hidden binding & leak-check literal list.

    Carries forward the previous full interval PLUS its start checkpoint when `overlap_window_enabled=True`,
    deduplicating strictly by immutable `obs_id` with ZERO predecessor stance/answer/rationale and strict
    scope continuity.
    """
    ensure_schema(store)
    now_ep = time.time() if now_ep is None else float(now_ep)
    as_of = iso_from_epoch(now_ep)

    div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, division))
    if not div:
        raise LookupError(f"division {division!r} not found in project {project!r}")

    direction = (div["direction"] or "min").strip().lower()
    if direction not in ("min", "max"):
        direction = "min"
    unit = _sanitize_neutral_unit(div["primary_metric"] or "metric_units")
    regime = (div["current_regime"] or "").strip()
    scope_key = _sha256_str(f"{div['kind']}|{direction}|{unit}|{regime}")[:16]

    rows = store.q(
        "SELECT * FROM league_entries WHERE project=? AND division=? ORDER BY updated_at DESC, id ASC",
        (project, division),
    )
    max_opts = int(cfg.get("max_options") or 6)
    allow_u = bool(cfg.get("provisional_u_trigger_enabled"))

    # Collect hidden identifiers & source producers for strict leak checking and role separation.
    forbidden_literals = {project, division}
    source_producers = set()
    for r in rows:
        if r.get("actor"):
            source_producers.add(str(r["actor"]).strip())
            forbidden_literals.add(str(r["actor"]).strip())
        for field in ("id", "name", "receipt_path", "job_id", "attest_id", "receipt_sha256"):
            v = str(r.get(field) or "").strip()
            if v:
                forbidden_literals.add(v)
        sec = _json_loads(r.get("secondary_json"), {})
        for alias in (sec.get("aliases") or []):
            if str(alias).strip():
                forbidden_literals.add(str(alias).strip())
        if sec.get("commit_sha"):
            forbidden_literals.add(str(sec["commit_sha"]).strip())

    # Select candidate entries (verified [T]/[B]/[F] first; include [U] ONLY when provisional opt-in or no verified).
    verified_rows = [r for r in rows if (r.get("belnap") or "U") in ("T", "B", "F")]
    provisional_rows = [r for r in rows if (r.get("belnap") or "U") == "U"]
    selected_rows = list(verified_rows[:max_opts])
    if allow_u and len(selected_rows) < max_opts:
        selected_rows.extend(provisional_rows[: max_opts - len(selected_rows)])

    # Check overlapping rotation state for carry-forward & scope continuity.
    rot = _rotation_row(store, project, division)
    scope_continuity = bool(rot["scope_key"] and rot["scope_key"] == scope_key)
    overlap_enabled = bool(cfg.get("overlap_window_enabled", True))
    carried_obs_by_entry = {}
    carried_obs_flat = []
    if overlap_enabled and scope_continuity:
        seen_carry = set()
        for src_list, wrole in ((rot["prev_start_checkpoint"], "start_checkpoint"),
                                (rot["prev_observations"], "carry_forward")):
            for item in (src_list or []):
                oid = item.get("obs_id")
                if not oid or oid in seen_carry:
                    continue
                seen_carry.add(oid)
                # Strict carry-forward sanitization: ONLY raw sanitized facts, ZERO predecessor stance/rationale!
                clean_item = {
                    "obs_id": oid,
                    "entry_id": item.get("entry_id") or "",
                    "observed_at": item.get("observed_at") or "",
                    "window_role": wrole,
                    "observation_status": item.get("observation_status") or "observed",
                    "value": _opt_float(item.get("value")),
                    "paired_metrics": item.get("paired_metrics") if isinstance(item.get("paired_metrics"), dict) else {},
                    "cost": item.get("cost") if isinstance(item.get("cost"), dict) else {},
                    "unit": item.get("unit") or unit,
                    "regime": item.get("regime") or regime,
                    "comparison_group": item.get("comparison_group") or "default",
                    "provenance_key": item.get("provenance_key") or "",
                    "provisional": bool(item.get("provisional")),
                }
                carried_obs_by_entry.setdefault(clean_item["entry_id"], []).append(clean_item)
                carried_obs_flat.append(clean_item)

    # Build current observations (strictly deduplicated against carried-forward obs_id!).
    current_obs_flat = []
    all_obs_for_reversal = list(carried_obs_flat)
    all_seen_obs_ids = {o["obs_id"] for o in carried_obs_flat}

    # Preserve slot mapping internally (slot_idx -> hidden entry_id / name); NEVER put entry_id/name in frozen_snapshot!
    slot_bindings = []
    options_sanitized = []
    missing_context = set()
    material_values_now = {}

    for idx, r in enumerate(selected_rows):
        sec = _json_loads(r.get("secondary_json"), {})
        obs_status = _entry_observation_status(r, sec)
        cost = _extract_cost_struct(r, sec, unit)
        paired = _extract_paired_metrics(r, sec)
        is_prov = (r.get("belnap") or "U") == "U"
        observed_at = str(sec.get("observed_at") or r.get("updated_at") or r.get("created_at") or as_of)
        cgroup = str(sec.get("comparison_group") or sec.get("input_key") or "default").strip()[:64]
        if _LEAK_PATH_RX.search(cgroup) or _LEAK_STANCE_LORE_RX.search(cgroup):
            cgroup = "default"
        val = _opt_float(r.get("primary_value"))
        if val is not None:
            material_values_now[r["id"]] = val

        # Support multi-checkpoint history arrays inside secondary_json["checkpoints"] if supplied, else current row.
        raw_ckpts = sec.get("checkpoints") if isinstance(sec.get("checkpoints"), list) else None
        entry_obs = list(carried_obs_by_entry.get(r["id"], []))
        if raw_ckpts:
            for ck in raw_ckpts:
                if not isinstance(ck, dict):
                    continue
                ck_val = _opt_float(ck.get("value", ck.get("primary_value")))
                ck_ts = str(ck.get("observed_at") or observed_at)
                ck_rsha = str(ck.get("receipt_sha256") or r.get("receipt_sha256") or "")
                ck_jid = str(ck.get("job_id") or r.get("job_id") or "")
                ck_att = str(ck.get("attest_id") or r.get("attest_id") or "")
                ck_paid = _opt_float(ck.get("paid_cost", cost.get("paid")))
                oid = _make_obs_id(project, division, r["id"], ck_rsha, ck_jid, ck_att, ck_val, ck_paid, ck_ts, scope_key)
                if oid in all_seen_obs_ids:
                    continue
                all_seen_obs_ids.add(oid)
                ck_prov = f"sha:{ck_rsha.lower()}" if ck_rsha else (
                    f"att:{ck_att.lower()}" if ck_att else (f"job:{ck_jid.lower()}" if ck_jid else _provenance_key(r))
                )
                o = {
                    "obs_id": oid,
                    "entry_id": r["id"],
                    "observed_at": ck_ts,
                    "window_role": "current",
                    "observation_status": ("measured_zero" if ck_val == 0.0 else ("observed" if ck_val is not None else "missing")),
                    "value": ck_val,
                    "paired_metrics": {"primary_value": ck_val} if ck_val is not None else {},
                    "cost": {**cost, "paid": ck_paid},
                    "unit": unit,
                    "regime": regime,
                    "comparison_group": cgroup,
                    "provenance_key": ck_prov,
                    "provisional": is_prov,
                }
                entry_obs.append(o)
                current_obs_flat.append(o)
                all_obs_for_reversal.append(o)
        else:
            oid = _make_obs_id(
                project, division, r["id"], r.get("receipt_sha256") or "",
                r.get("job_id") or "", r.get("attest_id") or "",
                val, cost.get("paid"), observed_at, scope_key,
            )
            if oid not in all_seen_obs_ids:
                all_seen_obs_ids.add(oid)
                o = {
                    "obs_id": oid,
                    "entry_id": r["id"],
                    "observed_at": observed_at,
                    "window_role": "current",
                    "observation_status": obs_status,
                    "value": val,
                    "paired_metrics": paired,
                    "cost": cost,
                    "unit": unit,
                    "regime": regime,
                    "comparison_group": cgroup,
                    "provenance_key": _provenance_key(r),
                    "provisional": is_prov,
                }
                entry_obs.append(o)
                current_obs_flat.append(o)
                all_obs_for_reversal.append(o)

        entry_missing = list(cost["unknown_fields"])
        if obs_status in ("missing", "silence", "invalid"):
            entry_missing.append(f"primary_observation:{obs_status}")
        if not (r.get("receipt_sha256") or r.get("attest_id") or r.get("job_id")):
            entry_missing.append("receipt_provenance")
        for mf in entry_missing:
            missing_context.add(mf)

        # Strip entry_id and provenance_key from the external-facing sanitized observation list!
        sanitized_obs = [
            {
                "obs_id": o["obs_id"],
                "observed_at": o["observed_at"],
                "window_role": o["window_role"],
                "observation_status": o["observation_status"],
                "paired_metrics": o["paired_metrics"],
                "cost": o["cost"],
                "provisional": bool(o["provisional"]),
            }
            for o in sorted(entry_obs, key=lambda x: (epoch(x["observed_at"]) or 0.0, x["obs_id"]))
        ]

        opt_obj = {
            "slot_idx": idx,
            "observation_status": obs_status,
            "provisional": bool(is_prov),
            "observations_count": len(sanitized_obs),
            "paired_metrics": paired,
            "cost": cost,
            "observations": sanitized_obs,
            "missing_fields": sorted(set(entry_missing)),
            "hard_constraints_status": {
                "parity_ok": paired.get("parity_ok", "unknown"),
                "decode_ok": paired.get("decode_ok", "unknown"),
            },
        }
        if extra_options_for_test and idx < len(extra_options_for_test):
            # Strictly for synthetic leak-scanner unit tests (injects free-text fields to verify fail-closed rejection).
            opt_obj.update(extra_options_for_test[idx])
        options_sanitized.append(opt_obj)
        slot_bindings.append({
            "slot_idx": idx,
            "entry_id": r["id"],
            "entry_name": r["name"],
            "is_champion": bool(r.get("is_champion") or (div.get("trusted_champion_id") == r["id"])),
            "provisional": bool(is_prov),
        })

    # Compute deterministic material delta vs previous rotation state (tiny <= floor changes do NOT reset plateau!).
    mat_floor = float(cfg.get("material_delta_floor") or 1.0)
    prev_vals = rot["last_material_values"] or {}
    material_changes = 0
    tiny_ignored_changes = 0
    for eid, new_v in material_values_now.items():
        if eid not in prev_vals:
            material_changes += 1
        else:
            old_v = _opt_float(prev_vals.get(eid))
            if old_v is None or abs(new_v - old_v) > mat_floor:
                material_changes += 1
            elif new_v != old_v:
                tiny_ignored_changes += 1

    # Detect reversals across the full overlapping observation window (verified + optional [U] provisional).
    fresh_reversals = _detect_reversals(
        all_obs_for_reversal, direction, mat_floor,
        include_provisional_u=allow_u,
        provisional_grace_s=int(cfg.get("provisional_grace_seconds") or 300),
        now_ep=now_ep,
    )
    seen_fps = set(rot["seen_reversal_fps"] or [])
    new_reversals = [rv for rv in fresh_reversals if rv["fingerprint"] not in seen_fps]

    # Neutral hard constraints (never include domain lore or paths).
    hard_constraints = []
    if div.get("target_value") is not None:
        hard_constraints.append({
            "kind": "target_threshold",
            "direction": direction,
            "value": float(div["target_value"]),
            "unit": unit,
        })

    # Incumbent reference stays strictly hidden on the trio row (never in frozen_snapshot!).
    incumbent_ref = ""
    if div.get("trusted_champion_id"):
        incumbent_ref = str(div["trusted_champion_id"])
    else:
        for sb_row in slot_bindings:
            if sb_row["is_champion"]:
                incumbent_ref = sb_row["entry_id"]
                break

    # Unique witness count strictly equals unique obs_id count (zero double-counting across overlap!).
    unique_obs_ids = sorted({o["obs_id"] for opt in options_sanitized for o in opt["observations"]})
    has_provisional = any(opt["provisional"] for opt in options_sanitized)

    frozen_snapshot = {
        "schema": SCHEMA_VERSION,
        "as_of": as_of,
        "decision_context": {
            "kind": str(div.get("kind") or "bracket"),
            "optimization_direction": direction,
            "metric_unit": unit,
            "overlap_window_active": bool(overlap_enabled and scope_continuity and len(carried_obs_flat) > 0),
            "scope_continuity": scope_continuity,
            "unique_observation_count": len(unique_obs_ids),
            "provisional_items_present": has_provisional,
            "provisional_warning": (
                "PROVISIONAL observations present: review-only diagnostic; NEVER infer verified trust or bypass promotion gates."
                if has_provisional else ""
            ),
        },
        "hard_constraints": hard_constraints,
        "missing_context_fields": sorted(missing_context),
        "options": options_sanitized,
    }
    snap_sha = _sha256_obj(frozen_snapshot)
    state_fp = _sha256_obj({
        "scope_key": scope_key,
        "obs_ids": unique_obs_ids,
        "values": sorted((k, round(v, 9)) for k, v in material_values_now.items()),
    })[:24]

    return {
        "frozen_snapshot": frozen_snapshot,
        "snapshot_sha256": snap_sha,
        "state_fingerprint": state_fp,
        "scope_key": scope_key,
        "slot_bindings": slot_bindings,
        "incumbent_ref_hidden": incumbent_ref,
        "forbidden_literals": sorted(forbidden_literals),
        "source_producers": sorted(source_producers),
        "material_changes": material_changes,
        "tiny_ignored_changes": tiny_ignored_changes,
        "material_values_now": material_values_now,
        "current_observations": current_obs_flat,
        "carried_observations": carried_obs_flat,
        "new_reversals": new_reversals,
        "rotation": rot,
        "has_provisional": has_provisional,
    }


def scan_packet_for_leaks(obj_or_text, *, role_mode="neutral_author", forbidden_literals=()):
    """Recursive fail-closed leak scanner over every key/string leaf in a leg packet or prompt.

    Catches hidden real candidate names, project/division slugs, actor IDs, home paths, stance/lore
    terms, cross-leg leaks (on A, B, C1), and contrarian framing leaks on neutral legs (A, C1).
    """
    hits = []
    # Pre-compile literal patterns
    lit_patterns = []
    for raw_lit in (forbidden_literals or ()):
        lit = str(raw_lit or "").strip()
        if not lit or len(lit) < 2:
            continue
        low = lit.lower()
        if len(lit) < 4:
            rx = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(lit)}(?![A-Za-z0-9_])", re.I)
            lit_patterns.append((lit, rx, None))
        else:
            norm = re.sub(r"[^a-z0-9]+", "", low)
            lit_patterns.append((lit, re.compile(re.escape(lit), re.I), norm if len(norm) >= 5 else None))

    def _scan_text(path, text):
        if not isinstance(text, str) or not text:
            return
        if _LEAK_PATH_RX.search(text):
            hits.append({"path": path, "kind": "home_or_user_path", "sample": text[:120]})
        m_stance = _LEAK_STANCE_LORE_RX.search(text)
        if m_stance:
            hits.append({"path": path, "kind": "stance_or_lore_term", "token": m_stance.group(0)})
        if role_mode in ("neutral_author", "tenth_man_reviewer", "auditor_precheck"):
            m_cl = _LEAK_CROSS_LEG_RX.search(text)
            if m_cl:
                hits.append({"path": path, "kind": "cross_leg_leak", "token": m_cl.group(0)})
        if role_mode in ("neutral_author", "auditor_precheck"):
            m_nf = _LEAK_NEUTRAL_FRAMING_RX.search(text)
            if m_nf:
                hits.append({"path": path, "kind": "non_neutral_framing_on_blind_leg", "token": m_nf.group(0)})
        low_norm = re.sub(r"[^a-z0-9]+", "", text.lower())
        for lit, rx, norm in lit_patterns:
            if rx.search(text) or (norm and norm in low_norm):
                hits.append({"path": path, "kind": "forbidden_literal", "token": lit[:48]})

    def _walk(node, path="$"):
        if isinstance(node, str):
            _scan_text(path, node)
        elif isinstance(node, dict):
            for k, v in node.items():
                ks = str(k)
                _scan_text(f"{path}.<key:{ks}>", ks)
                _walk(v, f"{path}.{ks}")
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                _walk(v, f"{path}[{i}]")

    _walk(obj_or_text)
    return {"ok": len(hits) == 0, "hits": hits}


def _opt_label(idx):
    if idx < 26:
        return f"OPT_{chr(ord('A') + idx)}"
    return f"OPT_{idx + 1}"


def render_leg_packet(frozen_snapshot, slot_bindings, *, role_mode, rng=None, max_packet_bytes=16384):
    """Render an anonymized per-leg packet with an INDEPENDENT randomized label permutation.

    `seal_map` maps `OPT_X -> {slot_idx, entry_id, entry_name}` and is NEVER placed inside the packet.
    """
    rng = rng or secrets.SystemRandom()
    opts = list(frozen_snapshot.get("options") or [])
    n = len(opts)
    perm = list(range(n))
    rng.shuffle(perm)

    by_slot = {int(b["slot_idx"]): b for b in (slot_bindings or [])}
    labeled_options = []
    seal_map = {}
    for pos, slot_idx in enumerate(perm):
        lbl = _opt_label(pos)
        o_copy = dict(opts[slot_idx])
        o_copy.pop("slot_idx", None)
        o_copy["option_id"] = lbl
        labeled_options.append(o_copy)
        b = by_slot.get(slot_idx, {"slot_idx": slot_idx, "entry_id": "", "entry_name": ""})
        seal_map[lbl] = {
            "slot_idx": slot_idx,
            "entry_id": b.get("entry_id") or "",
            "entry_name": b.get("entry_name") or "",
            "provisional": bool(b.get("provisional")),
        }

    packet = {
        "schema": SCHEMA_VERSION,
        "as_of": frozen_snapshot.get("as_of") or "",
        "decision_context": dict(frozen_snapshot.get("decision_context") or {}),
        "hard_constraints": list(frozen_snapshot.get("hard_constraints") or []),
        "missing_context_fields": list(frozen_snapshot.get("missing_context_fields") or []),
        "options": labeled_options,
    }
    raw = _canon_json(packet).encode("utf-8")
    if len(raw) > int(max_packet_bytes or 16384):
        raise ValueError(f"blind review packet exceeds max_packet_bytes ({len(raw)} > {max_packet_bytes})")
    return packet, seal_map, hashlib.sha256(raw).hexdigest()


def build_leg_prompt(packet, *, role_mode, audit_bundle=None):
    """Build the strictly role-appropriate prompt for Leg A, Leg B, Phase C1, or Phase C2."""
    opt_ids = [o["option_id"] for o in (packet.get("options") or [])]
    allowed_str = " | ".join(opt_ids + list(LEG_A_CHOICES_SPECIAL))
    pkt_json = json.dumps(packet, indent=2, ensure_ascii=False)

    if role_mode == "neutral_author":
        return (
            "You are an independent technical reviewer evaluating an anonymized decision table.\n"
            "Inspect ONLY the provided observations, costs, hard constraints, and missing fields.\n"
            "Do NOT use any external tools, files, or assumptions not present in the packet.\n"
            "If evidence is insufficient, choose ABSTAIN. If all provided options violate a hard bound "
            "or the framing itself is invalid, choose REFRAME_BOTH_INVALID.\n"
            "Respond with STRICT JSON ONLY (no prose outside JSON) matching:\n"
            "{\n"
            f'  "choice": "{allowed_str}",\n'
            '  "confidence": 0.0,\n'
            '  "rationale": "concise evidence-grounded reasoning (<= 500 chars)",\n'
            '  "cheapest_falsifier": "single cheapest observation or test that could disprove your choice",\n'
            '  "what_would_flip_choice": "concrete measurement or condition that would change the decision",\n'
            '  "missing_critical_fields": ["..."],\n'
            '  "hard_bound_conflicts": ["..."]\n'
            "}\n\n"
            f"DATA PACKET:\n{pkt_json}\n"
        )

    if role_mode == "tenth_man_reviewer":
        return (
            "You are acting as a Tenth Man reviewer evaluating an anonymized decision snapshot.\n"
            "Your job is to find what a team might miss: hidden assumptions, unpriced costs, weak or missing "
            "observations, confounding variables, boundary reversals, or cheaper falsifiers.\n"
            "IMPORTANT: You are NOT required to disagree. Choosing the strongest option supported by the "
            "evidence, choosing ABSTAIN, or choosing REFRAME_BOTH_INVALID are ALL completely valid outcomes. "
            "Never manufacture contrarianism.\n"
            "Do NOT use any external tools or external context.\n"
            "Respond with STRICT JSON ONLY (no prose outside JSON) matching:\n"
            "{\n"
            f'  "choice": "{allowed_str}",\n'
            '  "confidence": 0.0,\n'
            '  "rationale": "concise evidence-grounded reasoning (<= 500 chars)",\n'
            '  "cheapest_falsifier": "single cheapest observation or test that could disprove your choice",\n'
            '  "what_would_flip_choice": "concrete measurement or condition that would change the decision",\n'
            '  "missing_critical_fields": ["..."],\n'
            '  "hard_bound_conflicts": ["..."]\n'
            "}\n\n"
            f"DATA PACKET:\n{pkt_json}\n"
        )

    if role_mode == "auditor_precheck":
        return (
            "You are an independent evidence auditor performing a blind pre-audit check on an anonymized "
            "decision table BEFORE seeing any prior analysis.\n"
            "Check data completeness, observation status, explicit cost accounting, missing fields, and hard bounds.\n"
            "Do NOT use external tools or external context.\n"
            "Respond with STRICT JSON ONLY (no prose outside JSON) matching:\n"
            "{\n"
            f'  "choice": "{allowed_str}",\n'
            '  "evidence_quality": "strong | mixed | weak | insufficient",\n'
            '  "verified_facts_ok": true,\n'
            '  "confidence": 0.0,\n'
            '  "rationale": "concise evidence audit summary (<= 500 chars)",\n'
            '  "cheapest_falsifier": "single cheapest observation or test to falsify the leading claim",\n'
            '  "what_would_flip_choice": "concrete measurement or condition that would change the decision",\n'
            '  "missing_critical_fields": ["..."],\n'
            '  "hard_bound_conflicts": ["..."]\n'
            "}\n\n"
            f"DATA PACKET:\n{pkt_json}\n"
        )

    if role_mode == "auditor_cross_audit":
        bundle_json = json.dumps(audit_bundle or {}, indent=2, ensure_ascii=False)
        return (
            "You are the same independent evidence auditor now completing Phase 2 (cross-audit).\n"
            "Your blind Phase 1 evidence pre-check is already sealed. Now audit the two independent "
            "submissions strictly against the frozen facts, explicit costs, and missing fields.\n"
            "IMPORTANT: Majority vote does NOT establish truth, and disagreement grants ZERO authority. "
            "Later independent outcome adjudicates. Report factual errors, unsupported claims, missed risks, "
            "and the single strongest falsifier.\n"
            "Respond with STRICT JSON ONLY (no prose outside JSON) matching:\n"
            "{\n"
            '  "audit_verdict": "CONSISTENT_NEEDS_OUTCOME | MATERIAL_DISCREPANCY | EVIDENCE_INSUFFICIENT | REFRAME_REQUIRED",\n'
            '  "factual_errors_found": ["..."],\n'
            '  "unsupported_claims": ["..."],\n'
            '  "missed_risks": ["..."],\n'
            '  "strongest_falsifier": "single cheapest decisive falsifier across all submissions",\n'
            '  "missing_critical_fields": ["..."],\n'
            '  "audit_notes": "concise cross-audit findings (<= 600 chars)"\n'
            "}\n\n"
            f"ANONYMIZED AUDIT BUNDLE:\n{bundle_json}\n"
        )

    raise ValueError(f"unknown role_mode {role_mode!r}")


# ---------- Strict Output Parsing ----------

def _extract_strict_json(raw_text, max_output_bytes):
    if not isinstance(raw_text, str):
        raise ValueError("output is not text")
    raw = raw_text.strip()
    if not raw:
        raise ValueError("empty output")
    if len(raw.encode("utf-8")) > int(max_output_bytes or 8192):
        raise ValueError(f"output exceeds max_output_bytes ({max_output_bytes})")
    # Allow a single clean fenced JSON block with zero surrounding prose.
    if raw.startswith("```"):
        m = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", raw, re.S)
        if not m:
            raise ValueError("prose or malformed fence outside JSON")
        raw = m.group(1).strip()
    try:
        obj = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"invalid JSON output: {e}")
    if not isinstance(obj, dict):
        raise ValueError("output JSON must be an object")
    return obj


def _str_list(v, field_name, max_items=16, max_len=240):
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError(f"{field_name} must be a list of strings")
    out = []
    for item in v[:max_items]:
        if not isinstance(item, str):
            raise ValueError(f"{field_name} entries must be strings")
        s = " ".join(item.split()).strip()[:max_len]
        if s:
            out.append(s)
    return out


def parse_leg_output(raw_text, *, role_mode, allowed_option_ids, max_output_bytes=8192):
    """Strictly parse and validate one leg's JSON output; raises ValueError on prose or missing fields."""
    obj = _extract_strict_json(raw_text, max_output_bytes)
    if role_mode == "auditor_cross_audit":
        verdict = str(obj.get("audit_verdict") or "").strip().upper()
        if verdict not in AUDITOR_VERDICTS:
            raise ValueError(f"invalid audit_verdict {verdict!r}")
        falsifier = " ".join(str(obj.get("strongest_falsifier") or "").split()).strip()[:300]
        notes = " ".join(str(obj.get("audit_notes") or "").split()).strip()[:600]
        if not falsifier:
            raise ValueError("strongest_falsifier is required")
        if not notes:
            raise ValueError("audit_notes is required")
        return {
            "audit_verdict": verdict,
            "factual_errors_found": _str_list(obj.get("factual_errors_found"), "factual_errors_found"),
            "unsupported_claims": _str_list(obj.get("unsupported_claims"), "unsupported_claims"),
            "missed_risks": _str_list(obj.get("missed_risks"), "missed_risks"),
            "strongest_falsifier": falsifier,
            "missing_critical_fields": _str_list(obj.get("missing_critical_fields"), "missing_critical_fields"),
            "audit_notes": notes,
        }

    allowed = set(allowed_option_ids or ()) | set(LEG_A_CHOICES_SPECIAL)
    choice = str(obj.get("choice") or "").strip()
    if choice not in allowed:
        raise ValueError(f"choice {choice!r} not in allowed set {sorted(allowed)}")
    conf = _opt_float(obj.get("confidence"))
    if conf is None or not (0.0 <= conf <= 1.0):
        raise ValueError("confidence must be a finite number in [0.0, 1.0]")
    rationale = " ".join(str(obj.get("rationale") or "").split()).strip()[:500]
    falsifier = " ".join(str(obj.get("cheapest_falsifier") or "").split()).strip()[:300]
    flip = " ".join(str(obj.get("what_would_flip_choice") or "").split()).strip()[:300]
    if not rationale:
        raise ValueError("rationale is required")
    if not falsifier:
        raise ValueError("cheapest_falsifier is required")
    if not flip:
        raise ValueError("what_would_flip_choice is required")
    if "missing_critical_fields" not in obj or not isinstance(obj["missing_critical_fields"], list):
        raise ValueError("missing_critical_fields must be a JSON list")

    res = {
        "choice": choice,
        "confidence": round(conf, 4),
        "rationale": rationale,
        "cheapest_falsifier": falsifier,
        "what_would_flip_choice": flip,
        "missing_critical_fields": _str_list(obj.get("missing_critical_fields"), "missing_critical_fields"),
        "hard_bound_conflicts": _str_list(obj.get("hard_bound_conflicts"), "hard_bound_conflicts"),
    }
    if role_mode == "auditor_precheck":
        eq = str(obj.get("evidence_quality") or "").strip().lower()
        if eq not in AUDITOR_EVIDENCE_QUALITIES:
            raise ValueError(f"evidence_quality {eq!r} not in {AUDITOR_EVIDENCE_QUALITIES}")
        if not isinstance(obj.get("verified_facts_ok"), bool):
            raise ValueError("verified_facts_ok must be a boolean")
        res["evidence_quality"] = eq
        res["verified_facts_ok"] = obj["verified_facts_ok"]
    return res


# ---------- True Sealed Sandbox Isolation Spec & Subprocess Runner ----------

def _pick_account_for_provider(provider):
    """Find first configured non-banned account for provider, returning (account_name, config_dir)."""
    for a in discovery.accounts():
        if a.get("kind") == provider:
            return a.get("name") or provider, a.get("config_dir") or ""
    return provider, ""


def _resolve_cli(provider):
    from . import terminals
    return terminals.cli_bin(provider)


def build_sealed_exec_spec(provider, *, account=None, model=None, trio_id="dryrun", leg="A",
                           prepare_dirs=True, source_environ=None, hub=None):
    """Build a strictly isolated execution spec + programmatic isolation audit for one blind leg.

    Guarantees beyond empty cwd:
    - Env constructed strictly from `_ENV_ALLOWLIST` (ZERO SB_*, TMUX*, SSH_*, HF_*, GITHUB_*, VAST*, API keys).
    - Fresh per-leg isolated temp `cwd`, `HOME`, `TMPDIR`, `XDG_*`, and isolated provider config home
      containing ONLY minimal auth token files (ZERO GEMINI.md, AGENTS.md, brain/, sessions/, history.jsonl,
      skills/, memories/, conversation_summaries.db).
    - Read-only / sandboxed CLI flags only (NEVER --dangerously-skip-permissions or --dangerously-bypass-*).
    - Honest `isolation_audit` explicitly disclosing `network_namespace_blocked=False` for cloud inference APIs.
    """
    provider_ban.check_provider(provider, hub, model=model, action="blind_review.build_sealed_exec_spec")
    if provider not in ("antigravity", "codex"):
        raise ValueError(f"unsupported provider {provider!r}")

    src_env = os.environ if source_environ is None else source_environ
    acc_name, acc_dir = _pick_account_for_provider(provider)
    if account:
        acc_name = account
        for a in discovery.accounts():
            if a.get("name") == account and a.get("kind") == provider:
                acc_dir = a.get("config_dir") or acc_dir
                break

    # Build strict allowlisted env
    env = {}
    for k in _ENV_ALLOWLIST:
        if k in src_env and src_env[k] is not None:
            env[k] = str(src_env[k])
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["BROWSER"] = "/bin/false"

    stripped_keys = sorted(k for k in src_env.keys() if k not in env)

    if prepare_dirs:
        root_dir = tempfile.mkdtemp(prefix=f"sb-blind-{leg.lower()}-")
        os.chmod(root_dir, 0o700)
    else:
        root_dir = os.path.join(tempfile.gettempdir(), f"sb-blind-preview-{trio_id}-{leg.lower()}")

    cwd = os.path.join(root_dir, "cwd")
    iso_home = os.path.join(root_dir, "home")
    iso_tmp = os.path.join(root_dir, "tmp")
    xdg_cfg = os.path.join(root_dir, "xdg_config")
    xdg_cache = os.path.join(root_dir, "xdg_cache")
    xdg_data = os.path.join(root_dir, "xdg_data")
    xdg_state = os.path.join(root_dir, "xdg_state")
    codex_home = os.path.join(root_dir, "codex_home")
    agy_home = os.path.join(iso_home, ".gemini", "antigravity-cli")
    codex_out = os.path.join(iso_tmp, "codex-out.txt")

    copied_auth_files = []
    if prepare_dirs:
        for d in (cwd, iso_home, iso_tmp, xdg_cfg, xdg_cache, xdg_data, xdg_state):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)

    env["HOME"] = iso_home
    env["TMPDIR"] = iso_tmp
    env["XDG_CONFIG_HOME"] = xdg_cfg
    env["XDG_CACHE_HOME"] = xdg_cache
    env["XDG_DATA_HOME"] = xdg_data
    env["XDG_STATE_HOME"] = xdg_state

    exe = _resolve_cli(provider)
    if provider == "codex":
        env["CODEX_HOME"] = codex_home
        if prepare_dirs:
            os.makedirs(codex_home, mode=0o700, exist_ok=True)
            os.chmod(codex_home, 0o700)
            src_auth = os.path.join(os.path.expanduser(acc_dir or "~/.codex"), "auth.json")
            if os.path.isfile(src_auth):
                dst_auth = os.path.join(codex_home, "auth.json")
                shutil.copy2(src_auth, dst_auth)
                os.chmod(dst_auth, 0o600)
                copied_auth_files.append("auth.json")
            with open(os.path.join(codex_home, "config.toml"), "w", encoding="utf-8") as f:
                f.write("check_for_update_on_startup = false\n")
            os.chmod(os.path.join(codex_home, "config.toml"), 0o600)
        argv = [
            exe, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
            "-c", "check_for_update_on_startup=false", "-o", codex_out,
        ]
        if model:
            argv += ["-m", model]
        argv.append("-")
        provider_home = codex_home
    else:
        env["ANTIGRAVITY_HOME"] = agy_home
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        if prepare_dirs:
            os.makedirs(agy_home, mode=0o700, exist_ok=True)
            os.chmod(agy_home, 0o700)
            src_agy = os.path.expanduser(acc_dir or "~/.gemini/antigravity-cli")
            for fname in (
                "antigravity-oauth-token-unified",
                "antigravity-oauth-token-unified-session",
                "installation_id",
                "jetski_state.pbtxt",
            ):
                sp = os.path.join(src_agy, fname)
                if os.path.isfile(sp):
                    dp = os.path.join(agy_home, fname)
                    shutil.copy2(sp, dp)
                    os.chmod(dp, 0o600)
                    copied_auth_files.append(fname)
            settings_p = os.path.join(agy_home, "settings.json")
            with open(settings_p, "w", encoding="utf-8") as f:
                json.dump({"trustedWorkspaces": [cwd], "showTips": False, "showFeedbackSurvey": False}, f)
            os.chmod(settings_p, 0o600)
        argv = [exe, "--sandbox", "--input-format", "stream-json", "--output-format", "stream-json", "-p="]
        if model:
            from . import antigravity
            argv = [exe, "--model", antigravity.model_arg(model, exe)] + argv[1:]
        provider_home = agy_home

    # Programmatic self-audit of the constructed isolation spec.
    leaked_env = [k for k in env.keys() if k.startswith(_FORBIDDEN_ENV_PREFIXES)]
    danger_flags = [a for a in argv if "dangerously" in str(a).lower() or "bypass" in str(a).lower()]
    contaminated_found = []
    if prepare_dirs:
        for base in (cwd, iso_home, os.path.join(iso_home, ".gemini"), provider_home):
            if os.path.isdir(base):
                for entry in os.listdir(base):
                    if entry in _CONTAMINATED_SESSION_ARTIFACTS:
                        contaminated_found.append(os.path.join(base, entry))

    audit = {
        "provider": provider,
        "account": acc_name,
        "empty_cwd": (not os.listdir(cwd)) if prepare_dirs else True,
        "env_allowlist_only": True,
        "forbidden_env_absent": len(leaked_env) == 0,
        "leaked_env_keys": leaked_env,
        "stripped_env_count": len(stripped_keys),
        "isolated_home": True,
        "isolated_session_store": len(contaminated_found) == 0,
        "contaminated_artifacts_found": contaminated_found,
        "copied_auth_files": copied_auth_files,
        "tools_sandboxed_readonly": (("--sandbox" in argv) if provider == "antigravity" else ("-s" in argv and "read-only" in argv)),
        "no_dangerously_flags": len(danger_flags) == 0,
        "network_scope": "outbound_provider_inference_only_no_sb_hub_env_no_tools",
        "network_namespace_blocked": False,
        "temp_dir_cleaned_on_exit": True,
    }
    if not (audit["forbidden_env_absent"] and audit["isolated_session_store"]
            and audit["tools_sandboxed_readonly"] and audit["no_dangerously_flags"]):
        if prepare_dirs:
            shutil.rmtree(root_dir, ignore_errors=True)
        raise RuntimeError(f"sealed isolation audit failed: {audit}")

    return {
        "provider": provider,
        "account": acc_name,
        "model": model or "",
        "argv": argv,
        "cwd": cwd,
        "env": env,
        "root_dir": root_dir,
        "codex_out": codex_out if provider == "codex" else None,
        "prepared": bool(prepare_dirs),
        "isolation_audit": audit,
    }


def cleanup_sealed_exec_spec(spec):
    """Remove per-leg isolated temp directory (containing copied auth token & temp outputs)."""
    if spec and spec.get("prepared") and spec.get("root_dir"):
        shutil.rmtree(spec["root_dir"], ignore_errors=True)


def _exec_sealed_cli(spec, prompt, *, timeout_s=180):
    """Run one sealed blind reviewer subprocess in its own process group, returning (exit_code, output_text, err_text)."""
    provider = spec["provider"]
    if provider == "antigravity":
        stdin_text = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n"
    else:
        stdin_text = "Answer with strict JSON only; use no tool.\n\n" + prompt

    stdin_fp = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    stdout_fp = tempfile.TemporaryFile(mode="w+b")
    stderr_fp = tempfile.TemporaryFile(mode="w+b")
    proc = None
    timed_out = False
    try:
        stdin_fp.write(stdin_text)
        stdin_fp.flush()
        stdin_fp.seek(0)
        proc = subprocess.Popen(
            spec["argv"], stdin=stdin_fp, stdout=stdout_fp, stderr=stderr_fp,
            cwd=spec["cwd"], env=spec["env"], start_new_session=True,
        )
        deadline = time.monotonic() + max(10, int(timeout_s or 180))
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.2)
        if timed_out:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
        else:
            proc.wait(timeout=5)
        stdout_fp.flush()
        stdout_fp.seek(0)
        out = stdout_fp.read().decode("utf-8", errors="replace")
        stderr_fp.flush()
        stderr_fp.seek(0)
        err = stderr_fp.read().decode("utf-8", errors="replace")
    finally:
        for fp in (stdin_fp, stdout_fp, stderr_fp):
            try:
                fp.close()
            except OSError:
                pass

    if timed_out:
        return -9, "", (err or "") + f"\ntimed out after {timeout_s}s"

    if provider == "codex":
        out_p = spec.get("codex_out")
        if out_p and os.path.isfile(out_p) and os.path.getsize(out_p) > 0:
            with open(out_p, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
            if txt.strip():
                out = txt
        return proc.returncode, out, err

    # Parse antigravity stream-json result event
    results = []
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "result":
            results.append(ev.get("result") or {})
    if not results:
        return (proc.returncode or 1), "", (err or out)[-500:]
    last = results[-1]
    if last.get("status") != "SUCCESS":
        return 1, "", str(last.get("error") or f"agy status={last.get('status')}")[:500]
    return 0, str(last.get("response") or ""), err


# ---------- Role Separation, Cadence, & Trio State Machine ----------

def verify_role_separation(trio_row, leg_rows, *, source_producers=()):
    """Verify strict three-identity separation (`auditor != reviewer != author != source_producer`) & completeness."""
    errors = []
    by_leg = {r["leg"]: r for r in (leg_rows or [])}
    for req_leg, req_role in (("A", "neutral_author"), ("B", "tenth_man_reviewer"), ("C", "independent_auditor")):
        lr = by_leg.get(req_leg)
        if not lr:
            errors.append(f"missing_leg_{req_leg}")
            continue
        if lr.get("role_mode") != req_role:
            errors.append(f"wrong_role_{req_leg}:{lr.get('role_mode')}")
        if lr.get("state") != "COMMITTED":
            errors.append(f"leg_{req_leg}_not_committed:{lr.get('state')}")
        if not lr.get("commit_sha256"):
            errors.append(f"leg_{req_leg}_missing_commit_sha256")
        if req_leg == "C":
            if not lr.get("pre_audit_commit_sha256"):
                errors.append("leg_C_missing_pre_audit_commit_sha256")
            if not lr.get("pre_audit_committed_at") or not lr.get("audit_started_at"):
                errors.append("leg_C_missing_pre_audit_ordering_timestamps")
            else:
                aud_ep = epoch(lr["audit_started_at"]) or 0.0
                if aud_ep < (epoch(lr["pre_audit_committed_at"]) or 0.0):
                    errors.append("leg_C_audit_started_before_precheck_commit")
                # C-1830-1: Leg C cross-audit MUST NOT start until BOTH Leg A and Leg B have committed!
                la_row = by_leg.get("A")
                lb_row = by_leg.get("B")
                if not la_row or not la_row.get("committed_at") or aud_ep < (epoch(la_row["committed_at"]) or 0.0):
                    errors.append("leg_C_audit_started_before_leg_A_commit")
                if not lb_row or not lb_row.get("committed_at") or aud_ep < (epoch(lb_row["committed_at"]) or 0.0):
                    errors.append("leg_C_audit_started_before_leg_B_commit")

    ids = [by_leg[k]["identity_id"] for k in ("A", "B", "C") if k in by_leg and by_leg[k].get("identity_id")]
    if len(ids) != 3 or len(set(ids)) != 3:
        errors.append("reused_or_missing_identity_across_roles")

    prod_set = {str(p).strip().lower() for p in (source_producers or ()) if str(p).strip()}
    for k in ("A", "B", "C"):
        if k in by_leg and (by_leg[k].get("identity_id") or "").strip().lower() in prod_set:
            errors.append(f"leg_{k}_matches_source_producer")

    return {"ok": len(errors) == 0, "errors": errors, "identities": ids}


def compute_effective_interval_hours(cfg, movement_count):
    """Event-aware cadence scaling: fast verified material progress shortens interval down to min_interval_hours."""
    min_h = float(cfg["min_interval_hours"])
    base_h = float(cfg["base_interval_hours"])
    max_h = float(cfg["max_interval_hours"])
    thr = max(1, int(cfg["events_fast_threshold"]))
    mc = max(0, int(movement_count or 0))
    if mc == 0:
        return max_h
    if mc >= thr:
        return min_h
    frac = float(mc) / float(thr)
    return round(base_h - frac * (base_h - min_h), 4)


def _is_fleet_halted(hub):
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


def _scope_still_valid(store, trio_row):
    """Check whether the trio's division and referenced candidate entries still exist in the project."""
    div = store.one(
        "SELECT id, kind, direction, primary_metric, current_regime FROM league_divisions WHERE project=? AND slug=?",
        (trio_row["project"], trio_row["division"]),
    )
    if not div:
        return False, "division_deleted"
    cnt = store.one(
        "SELECT COUNT(*) AS n FROM league_entries WHERE project=? AND division=?",
        (trio_row["project"], trio_row["division"]),
    )
    if int((cnt or {}).get("n") or 0) < 2:
        return False, "insufficient_candidates"
    return True, ""


def _pick_leg_provider(cfg, leg_index):
    provs = list(cfg.get("providers") or ["antigravity", "codex"])
    if not provs:
        provs = ["antigravity"]
    if cfg.get("cross_provider_preferred", True) and len(provs) >= 2:
        return provs[leg_index % len(provs)]
    return provs[0]


def _make_identity(leg, trio_id, provider):
    return f"blind-{leg.lower()}-{provider}-{trio_id[-6:]}-{secrets.token_hex(4)}"


def _expire_trio_unscored(store, trio_id, reason, *, now_ep=None):
    ts = iso_from_epoch(now_ep) if now_ep is not None else now()
    t = store.one("SELECT project, division, state FROM blind_review_trios WHERE id=?", (trio_id,))
    if not t or t["state"] in TRIO_TERMINAL_STATES:
        return False
    store.x(
        "UPDATE blind_review_trios SET state='INCOMPLETE_UNSCORED', comparison_outcome='UNSCORED', "
        "revealed_at='', reveal_json='{}', cancel_reason=?, updated_at=? WHERE id=? AND state NOT IN ('COMPLETED_REVEALED','INCOMPLETE_UNSCORED','CANCELLED','LEAK_BLOCKED')",
        (reason, ts, trio_id),
    )
    _log_event(store, t["project"], "trio_incomplete_unscored", division=t["division"], trio_id=trio_id,
               detail={"reason": reason, "prev_state": t["state"]}, ts=ts)
    return True


def cancel_trio(store, project, trio_id, reason="cancelled", *, actor="owner", now_ep=None):
    """Cancel an active/pending trio cleanly without revealing or scoring any partial leg."""
    ensure_schema(store)
    ts = iso_from_epoch(now_ep) if now_ep is not None else now()
    with store.tx():
        t = store.one("SELECT * FROM blind_review_trios WHERE id=? AND project=?", (trio_id, project))
        if not t:
            raise LookupError(f"blind review trio {trio_id!r} not found in project {project!r}")
        if t["state"] in TRIO_TERMINAL_STATES:
            return get_trio(store, project, trio_id)
        store.x(
            "UPDATE blind_review_trios SET state='CANCELLED', comparison_outcome='UNSCORED', "
            "revealed_at='', reveal_json='{}', cancel_reason=?, updated_at=? WHERE id=?",
            (f"{reason} (by {actor})", ts, trio_id),
        )
        store.x(
            "UPDATE blind_review_legs SET state='CANCELLED', updated_at=? "
            "WHERE trio_id=? AND state IN ('PENDING','RUNNING')",
            (ts, trio_id),
        )
        _log_event(store, project, "trio_cancelled", division=t["division"], trio_id=trio_id,
                   detail={"reason": reason, "actor": actor, "prev_state": t["state"]}, ts=ts)
    return get_trio(store, project, trio_id)


def _unseal_choice(choice, seal_map):
    if choice in LEG_A_CHOICES_SPECIAL:
        return choice, choice
    info = (seal_map or {}).get(choice) or {}
    return info.get("entry_id") or "", info.get("entry_name") or ""


def _leg_outcome_vs_incumbent(unsealed_id, incumbent_ref):
    if unsealed_id == "ABSTAIN":
        return "ABSTAIN"
    if unsealed_id == "REFRAME_BOTH_INVALID":
        return "REFRAME_BOTH_INVALID"
    if not incumbent_ref:
        return "PICKED_NO_INCUMBENT"
    return "AGREE" if unsealed_id == incumbent_ref else "DISAGREE"


def _joint_reveal_and_complete(store, trio_id, *, now_ep=None, rotation_update=None):
    """Joint commit-before-reveal for a complete 3-role trio ONLY when A, B, and C (C1+C2) all committed."""
    now_ep = time.time() if now_ep is None else float(now_ep)
    ts = iso_from_epoch(now_ep)
    with store.tx():
        t = store.one("SELECT * FROM blind_review_trios WHERE id=?", (trio_id,))
        if not t:
            return None
        if t["state"] in TRIO_TERMINAL_STATES:
            return get_trio(store, t["project"], trio_id)
        legs = store.q("SELECT * FROM blind_review_legs WHERE trio_id=? ORDER BY leg ASC", (trio_id,))
        src_prods = _json_loads(t["source_producers_json"], [])
        sep = verify_role_separation(t, legs, source_producers=src_prods)
        if not sep["ok"]:
            _expire_trio_unscored(store, trio_id, "role_separation_or_incomplete:" + ",".join(sep["errors"]), now_ep=now_ep)
            return get_trio(store, t["project"], trio_id)

        by_leg = {r["leg"]: r for r in legs}
        la, lb, lc = by_leg["A"], by_leg["B"], by_leg["C"]
        sa = _json_loads(la["seal_map_json"], {})
        sb = _json_loads(lb["seal_map_json"], {})
        sc = _json_loads(lc["seal_map_json"], {})
        ca = _json_loads(la["commit_json"], {})
        cb = _json_loads(lb["commit_json"], {})
        cc_pre = _json_loads(lc["pre_audit_commit_json"], {})
        cc_aud = _json_loads(lc["commit_json"], {})
        inc = t["incumbent_ref_hidden"] or ""

        a_id, a_name = _unseal_choice(ca.get("choice"), sa)
        b_id, b_name = _unseal_choice(cb.get("choice"), sb)
        c_id, c_name = _unseal_choice(cc_pre.get("choice"), sc)

        a_out = _leg_outcome_vs_incumbent(a_id, inc)
        b_out = _leg_outcome_vs_incumbent(b_id, inc)
        c_out = _leg_outcome_vs_incumbent(c_id, inc)

        # Pair/trio comparison outcome (NEVER majority-vote truth; disagreement grants zero authority!)
        if "REFRAME_BOTH_INVALID" in (a_out, b_out, c_out) or cc_aud.get("audit_verdict") == "REFRAME_REQUIRED":
            comp = "REFRAME_FLAGGED"
        elif a_out == "ABSTAIN" and b_out == "ABSTAIN":
            comp = "BOTH_ABSTAIN"
        elif a_out == "ABSTAIN" or b_out == "ABSTAIN":
            comp = "PARTIAL_ABSTAIN"
        elif a_out == "AGREE" and b_out == "AGREE":
            comp = "BOTH_AGREE" if c_out in ("AGREE", "PICKED_NO_INCUMBENT") else "AB_AGREE_AUDITOR_DIVERGED"
        elif a_out == "DISAGREE" and b_out == "DISAGREE":
            comp = "BOTH_DISAGREE_SAME" if a_id == b_id else "BOTH_DISAGREE_SPLIT"
        elif a_out == "AGREE" and b_out == "DISAGREE":
            comp = "A_AGREE_B_DISAGREE"
        elif a_out == "DISAGREE" and b_out == "AGREE":
            comp = "A_DISAGREE_B_AGREE"
        else:
            comp = "PICKED_SAME" if a_id == b_id else "PICKED_SPLIT"

        def _dedupe(items):
            out = []
            seen = set()
            for x in items:
                s = str(x or "").strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
            return out

        # ALWAYS surface falsifiers, flip conditions, and missing critical fields EVEN WHEN ALL AGREE!
        reveal = {
            "schema": SCHEMA_VERSION,
            "trio_id": trio_id,
            "revealed_at": ts,
            "snapshot_sha256": t["snapshot_sha256"],
            "temporal_skew_s": t["temporal_skew_s"],
            "provisional": bool(t["provisional"]),
            "trust_inferred_from_U": False,
            "bypasses_promotion_gates": False,
            "comparison_outcome": comp,
            "incumbent_ref": inc or None,
            "role_separation_verified": True,
            "identities": {"A": la["identity_id"], "B": lb["identity_id"], "C": lc["identity_id"]},
            "seal_map_sha256s": {
                "A": _sha256_obj(sa)[:16],
                "B": _sha256_obj(sb)[:16],
                "C": _sha256_obj(sc)[:16],
            },
            "leg_a_neutral_author": {
                "leg_id": la["id"],
                "identity_id": la["identity_id"],
                "choice_ref": a_id,
                "choice_name": a_name,
                "leg_outcome": a_out,
                "confidence": ca.get("confidence"),
                "rationale": ca.get("rationale"),
                "cheapest_falsifier": ca.get("cheapest_falsifier"),
                "what_would_flip_choice": ca.get("what_would_flip_choice"),
                "missing_critical_fields": ca.get("missing_critical_fields") or [],
                "hard_bound_conflicts": ca.get("hard_bound_conflicts") or [],
                "commit_sha256": la["commit_sha256"],
                "committed_at": la["committed_at"],
            },
            "leg_b_tenth_man_reviewer": {
                "leg_id": lb["id"],
                "identity_id": lb["identity_id"],
                "choice_ref": b_id,
                "choice_name": b_name,
                "leg_outcome": b_out,
                "confidence": cb.get("confidence"),
                "rationale": cb.get("rationale"),
                "cheapest_falsifier": cb.get("cheapest_falsifier"),
                "what_would_flip_choice": cb.get("what_would_flip_choice"),
                "missing_critical_fields": cb.get("missing_critical_fields") or [],
                "hard_bound_conflicts": cb.get("hard_bound_conflicts") or [],
                "commit_sha256": lb["commit_sha256"],
                "committed_at": lb["committed_at"],
            },
            "leg_c_independent_auditor": {
                "leg_id": lc["id"],
                "identity_id": lc["identity_id"],
                "pre_audit_choice_ref": c_id,
                "pre_audit_choice_name": c_name,
                "pre_audit_leg_outcome": c_out,
                "pre_audit_evidence_quality": cc_pre.get("evidence_quality"),
                "pre_audit_verified_facts_ok": cc_pre.get("verified_facts_ok"),
                "pre_audit_cheapest_falsifier": cc_pre.get("cheapest_falsifier"),
                "pre_audit_what_would_flip_choice": cc_pre.get("what_would_flip_choice"),
                "pre_audit_commit_sha256": lc["pre_audit_commit_sha256"],
                "pre_audit_committed_at": lc["pre_audit_committed_at"],
                "audit_started_at": lc["audit_started_at"],
                "audit_verdict": cc_aud.get("audit_verdict"),
                "factual_errors_found": cc_aud.get("factual_errors_found") or [],
                "unsupported_claims": cc_aud.get("unsupported_claims") or [],
                "missed_risks": cc_aud.get("missed_risks") or [],
                "strongest_falsifier": cc_aud.get("strongest_falsifier"),
                "missing_critical_fields": cc_aud.get("missing_critical_fields") or [],
                "audit_notes": cc_aud.get("audit_notes"),
                "audit_commit_sha256": lc["commit_sha256"],
                "audit_committed_at": lc["committed_at"],
            },
            "combined_cheapest_falsifiers": _dedupe([
                ca.get("cheapest_falsifier"),
                cb.get("cheapest_falsifier"),
                cc_pre.get("cheapest_falsifier"),
                cc_aud.get("strongest_falsifier"),
            ]),
            "combined_what_would_flip_choice": _dedupe([
                ca.get("what_would_flip_choice"),
                cb.get("what_would_flip_choice"),
                cc_pre.get("what_would_flip_choice"),
            ]),
            "combined_missing_critical_fields": _dedupe(
                (ca.get("missing_critical_fields") or [])
                + (cb.get("missing_critical_fields") or [])
                + (cc_pre.get("missing_critical_fields") or [])
                + (cc_aud.get("missing_critical_fields") or [])
            ),
            "combined_hard_bound_conflicts": _dedupe(
                (ca.get("hard_bound_conflicts") or [])
                + (cb.get("hard_bound_conflicts") or [])
                + (cc_pre.get("hard_bound_conflicts") or [])
            ),
            "review_only": True,
            "permission_to_act": False,
            "automatic_override": False,
            "majority_vote_truth": False,
            "disagreement_grants_authority": False,
            "adjudicated_by": "later_independent_outcome",
        }

        store.x(
            "UPDATE blind_review_legs SET state='REVEALED', unsealed_choice=?, leg_outcome=?, revealed_at=?, updated_at=? WHERE id=?",
            (a_id, a_out, ts, ts, la["id"]),
        )
        store.x(
            "UPDATE blind_review_legs SET state='REVEALED', unsealed_choice=?, leg_outcome=?, revealed_at=?, updated_at=? WHERE id=?",
            (b_id, b_out, ts, ts, lb["id"]),
        )
        store.x(
            "UPDATE blind_review_legs SET state='REVEALED', unsealed_choice=?, leg_outcome=?, revealed_at=?, updated_at=? WHERE id=?",
            (c_id, c_out, ts, ts, lc["id"]),
        )
        store.x(
            "UPDATE blind_review_trios SET state='COMPLETED_REVEALED', comparison_outcome=?, reveal_json=?, "
            "revealed_at=?, updated_at=? WHERE id=?",
            (comp, json.dumps(reveal, ensure_ascii=False), ts, ts, trio_id),
        )

        # Advance overlapping rotation handoff window + clear latched reversals covered by this completed review!
        rot = _rotation_row(store, t["project"], t["division"])
        covered_ids = set(_json_loads(t["latched_reversal_ids_json"], []))
        rot["latched_reversals"] = [rv for rv in (rot["latched_reversals"] or []) if rv.get("id") not in covered_ids]
        rot["last_revealed_trio_id"] = trio_id
        rot["last_revealed_fingerprint"] = t["state_fingerprint"]
        if rotation_update:
            rot["scope_key"] = rotation_update.get("scope_key") or rot["scope_key"]
            rot["prev_interval_start_at"] = rotation_update.get("interval_start_at") or t["created_at"]
            rot["prev_interval_end_at"] = ts
            # Preserve the earliest observation per candidate as the start checkpoint + full interval observations!
            cur_obs = list(rotation_update.get("current_observations") or [])
            if cur_obs:
                by_e = {}
                for o in sorted(cur_obs, key=lambda x: (epoch(x.get("observed_at")) or 0.0, x.get("obs_id") or "")):
                    eid = o.get("entry_id") or ""
                    if eid and eid not in by_e:
                        by_e[eid] = o
                rot["prev_start_checkpoint"] = list(by_e.values())
                rot["prev_observations"] = cur_obs
            if rotation_update.get("material_values_now"):
                rot["last_material_values"] = rotation_update["material_values_now"]
                rot["last_material_at"] = ts
        _save_rotation_row(store, rot, ts=ts)
        _log_event(store, t["project"], "joint_reveal_complete", division=t["division"], trio_id=trio_id,
                   detail={"comparison_outcome": comp, "a": a_out, "b": b_out, "c_pre": c_out,
                           "audit_verdict": cc_aud.get("audit_verdict"), "temporal_skew_s": t["temporal_skew_s"]}, ts=ts)
    return get_trio(store, t["project"], trio_id)


def _run_provider_call(hub, provider, prompt, *, leg, trio_id, timeout_s, runner_fn=None):
    """Execute one sealed call (via injectable runner_fn in tests, or sealed CLI subprocess in live mode)."""
    spec = build_sealed_exec_spec(provider, trio_id=trio_id, leg=leg, prepare_dirs=(runner_fn is None), hub=hub)
    t0 = time.monotonic()
    try:
        if runner_fn is not None:
            raw = runner_fn(leg=leg, provider=provider, prompt=prompt, spec=spec)
            rc = 0
            err = ""
            if isinstance(raw, tuple):
                rc, raw, err = raw
            elapsed = round(time.monotonic() - t0, 3)
            return rc, str(raw or ""), str(err or ""), elapsed, spec["isolation_audit"], spec["account"], spec["model"]
        rc, out, err = _exec_sealed_cli(spec, prompt, timeout_s=timeout_s)
        elapsed = round(time.monotonic() - t0, 3)
        return rc, out, err, elapsed, spec["isolation_audit"], spec["account"], spec["model"]
    finally:
        cleanup_sealed_exec_spec(spec)


def _execute_leg_a(hub, trio_id, leg_id, cfg, snap_bundle, *, now_ep=None, runner_fn=None):
    """Execute Leg A (neutral author) -> immutable commit -> transition to A_COMMITTED_WAITING_B (ZERO reveal!)."""
    store = hub.s
    now_ep = time.time() if now_ep is None else float(now_ep)
    ts_start = iso_from_epoch(now_ep)

    t = store.one("SELECT * FROM blind_review_trios WHERE id=?", (trio_id,))
    la = store.one("SELECT * FROM blind_review_legs WHERE id=?", (leg_id,))
    if not t or not la or t["state"] != "A_RUNNING":
        return {"status": "skipped"}

    frozen = _json_loads(t["frozen_snapshot_json"], {})
    packet = _json_loads(la["packet_json"], {})
    seal_map = _json_loads(la["seal_map_json"], {})
    prompt = build_leg_prompt(packet, role_mode="neutral_author")

    # Deep fail-closed leak scan on BOTH packet and full prompt BEFORE spawn!
    lchk = scan_packet_for_leaks(
        {"packet": packet, "prompt": prompt},
        role_mode="neutral_author",
        forbidden_literals=snap_bundle["forbidden_literals"],
    )
    if not lchk["ok"]:
        with store.tx():
            store.x("UPDATE blind_review_legs SET state='LEAK_BLOCKED', error=?, updated_at=? WHERE id=?",
                    (json.dumps(lchk["hits"][:8]), ts_start, leg_id))
            store.x("UPDATE blind_review_trios SET state='LEAK_BLOCKED', comparison_outcome='UNSCORED', "
                    "cancel_reason='leg_a_leak_blocked', updated_at=? WHERE id=?", (ts_start, trio_id))
            _log_event(store, t["project"], "leak_blocked", division=t["division"], trio_id=trio_id,
                       leg_id=leg_id, detail={"leg": "A", "hits": lchk["hits"][:8]}, ts=ts_start)
        return {"status": "leak_blocked", "hits": lchk["hits"]}

    store.x("UPDATE blind_review_legs SET state='RUNNING', started_at=?, updated_at=? WHERE id=?",
            (ts_start, ts_start, leg_id))
    rc, out, err, elapsed, iso_audit, acc, model = _run_provider_call(
        hub, la["provider"], prompt, leg="A", trio_id=trio_id,
        timeout_s=cfg["timeout_seconds"], runner_fn=runner_fn,
    )
    done_ep = now_ep if runner_fn is not None else time.time()
    ts_done = iso_from_epoch(done_ep)

    if rc != 0:
        st = "TIMED_OUT" if rc == -9 else "FAILED"
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state=?, error=?, elapsed_s=?, llm_calls=1, isolation_audit_json=?, "
                "account=?, model=?, updated_at=? WHERE id=?",
                (st, (err or f"exit {rc}")[:400], elapsed, json.dumps(iso_audit), acc, model, ts_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_a_{st.lower()}", now_ep=done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_a_{st.lower()}"}

    try:
        commit_obj = parse_leg_output(
            out, role_mode="neutral_author",
            allowed_option_ids=list(seal_map.keys()),
            max_output_bytes=cfg["max_output_bytes"],
        )
    except ValueError as e:
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state='INVALID_OUTPUT', error=?, elapsed_s=?, llm_calls=1, "
                "isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
                (str(e)[:400], elapsed, json.dumps(iso_audit), acc, model, ts_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_a_invalid_output:{e}", now_ep=done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_a_invalid_output:{e}"}

    commit_sha = _sha256_obj(commit_obj)
    due_ep = done_ep + float(cfg["leg_b_delay_seconds"])
    due_iso = iso_from_epoch(due_ep)
    with store.tx():
        # Verify trio was not cancelled while running
        cur_t = store.one("SELECT state FROM blind_review_trios WHERE id=?", (trio_id,))
        if not cur_t or cur_t["state"] != "A_RUNNING":
            return {"status": "aborted_during_run"}
        store.x(
            "UPDATE blind_review_legs SET state='COMMITTED', commit_sha256=?, commit_json=?, committed_at=?, "
            "elapsed_s=?, llm_calls=1, isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
            (commit_sha, json.dumps(commit_obj, ensure_ascii=False), ts_done, elapsed,
             json.dumps(iso_audit), acc, model, ts_done, leg_id),
        )
        store.x(
            "UPDATE blind_review_trios SET state='A_COMMITTED_WAITING_B', leg_b_due_at=?, updated_at=? WHERE id=?",
            (due_iso, ts_done, trio_id),
        )
        _log_event(store, t["project"], "leg_a_committed", division=t["division"], trio_id=trio_id, leg_id=leg_id,
                   detail={"commit_sha256": commit_sha[:16], "leg_b_due_at": due_iso, "delay_s": cfg["leg_b_delay_seconds"]},
                   ts=ts_done)
    return {"status": "a_committed_waiting_b", "trio_id": trio_id, "leg_b_due_at": due_iso}


def _execute_leg_b(hub, trio_id, leg_id, cfg, forbidden_literals, *, now_ep=None, runner_fn=None):
    """Execute Leg B (explicit Tenth Man reviewer, >=600s after A commit, strictly blind to A)."""
    store = hub.s
    now_ep = time.time() if now_ep is None else float(now_ep)
    ts_start = iso_from_epoch(now_ep)

    t = store.one("SELECT * FROM blind_review_trios WHERE id=?", (trio_id,))
    lb = store.one("SELECT * FROM blind_review_legs WHERE id=?", (leg_id,))
    if not t or not lb or t["state"] != "B_RUNNING":
        return {"status": "skipped"}

    packet = _json_loads(lb["packet_json"], {})
    seal_map = _json_loads(lb["seal_map_json"], {})
    prompt = build_leg_prompt(packet, role_mode="tenth_man_reviewer")

    lchk = scan_packet_for_leaks(
        {"packet": packet, "prompt": prompt},
        role_mode="tenth_man_reviewer",
        forbidden_literals=forbidden_literals,
    )
    if not lchk["ok"]:
        with store.tx():
            store.x("UPDATE blind_review_legs SET state='LEAK_BLOCKED', error=?, updated_at=? WHERE id=?",
                    (json.dumps(lchk["hits"][:8]), ts_start, leg_id))
            _expire_trio_unscored(store, trio_id, "leg_b_leak_blocked", now_ep=now_ep)
        return {"status": "incomplete_unscored", "reason": "leg_b_leak_blocked"}

    store.x("UPDATE blind_review_legs SET state='RUNNING', started_at=?, updated_at=? WHERE id=?",
            (ts_start, ts_start, leg_id))
    rc, out, err, elapsed, iso_audit, acc, model = _run_provider_call(
        hub, lb["provider"], prompt, leg="B", trio_id=trio_id,
        timeout_s=cfg["timeout_seconds"], runner_fn=runner_fn,
    )
    done_ep = now_ep if runner_fn is not None else time.time()
    ts_done = iso_from_epoch(done_ep)

    if rc != 0:
        st = "TIMED_OUT" if rc == -9 else "FAILED"
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state=?, error=?, elapsed_s=?, llm_calls=1, isolation_audit_json=?, "
                "account=?, model=?, updated_at=? WHERE id=?",
                (st, (err or f"exit {rc}")[:400], elapsed, json.dumps(iso_audit), acc, model, ts_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_b_{st.lower()}", now_ep=done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_b_{st.lower()}"}

    try:
        commit_obj = parse_leg_output(
            out, role_mode="tenth_man_reviewer",
            allowed_option_ids=list(seal_map.keys()),
            max_output_bytes=cfg["max_output_bytes"],
        )
    except ValueError as e:
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state='INVALID_OUTPUT', error=?, elapsed_s=?, llm_calls=1, "
                "isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
                (str(e)[:400], elapsed, json.dumps(iso_audit), acc, model, ts_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_b_invalid_output:{e}", now_ep=done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_b_invalid_output:{e}"}

    commit_sha = _sha256_obj(commit_obj)
    with store.tx():
        cur_t = store.one("SELECT state FROM blind_review_trios WHERE id=?", (trio_id,))
        if not cur_t or cur_t["state"] != "B_RUNNING":
            return {"status": "aborted_during_run"}
        store.x(
            "UPDATE blind_review_legs SET state='COMMITTED', commit_sha256=?, commit_json=?, committed_at=?, "
            "elapsed_s=?, llm_calls=1, isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
            (commit_sha, json.dumps(commit_obj, ensure_ascii=False), ts_done, elapsed,
             json.dumps(iso_audit), acc, model, ts_done, leg_id),
        )
        store.x(
            "UPDATE blind_review_trios SET state='AB_COMMITTED_WAITING_C', updated_at=? WHERE id=?",
            (ts_done, trio_id),
        )
        _log_event(store, t["project"], "leg_b_committed", division=t["division"], trio_id=trio_id, leg_id=leg_id,
                   detail={"commit_sha256": commit_sha[:16], "temporal_skew_s": t["temporal_skew_s"]}, ts=ts_done)
    return {"status": "ab_committed_waiting_c", "trio_id": trio_id}


def _build_anonymized_audit_bundle(frozen_snapshot, la, lb, lc, pre_commit):
    """Build Phase C2 cross-audit bundle translating A, B, and C1 choices into C's anonymized option labels.

    Zero real candidate names, zero incumbent/champion labels, zero project/division slugs.
    """
    sa = _json_loads(la["seal_map_json"], {})
    sb = _json_loads(lb["seal_map_json"], {})
    sc = _json_loads(lc["seal_map_json"], {})
    ca = _json_loads(la["commit_json"], {})
    cb = _json_loads(lb["commit_json"], {})

    # Map slot_idx -> C's option label so all three submissions speak a common anonymized vocabulary.
    slot_to_c_lbl = {int(v["slot_idx"]): k for k, v in sc.items() if "slot_idx" in v}

    def _remap(choice, seal_map):
        if choice in LEG_A_CHOICES_SPECIAL:
            return choice
        info = seal_map.get(choice) or {}
        sidx = info.get("slot_idx")
        return slot_to_c_lbl.get(int(sidx), "UNKNOWN") if sidx is not None else "UNKNOWN"

    return {
        "schema": SCHEMA_VERSION,
        "frozen_snapshot_packet": _json_loads(lc["packet_json"], {}),
        "auditor_sealed_precheck": {
            "choice": pre_commit.get("choice"),
            "evidence_quality": pre_commit.get("evidence_quality"),
            "verified_facts_ok": pre_commit.get("verified_facts_ok"),
            "cheapest_falsifier": pre_commit.get("cheapest_falsifier"),
            "what_would_flip_choice": pre_commit.get("what_would_flip_choice"),
            "missing_critical_fields": pre_commit.get("missing_critical_fields") or [],
            "pre_audit_commit_sha256": _sha256_obj(pre_commit)[:16],
        },
        "submission_1_neutral": {
            "choice": _remap(ca.get("choice"), sa),
            "confidence": ca.get("confidence"),
            "rationale": ca.get("rationale"),
            "cheapest_falsifier": ca.get("cheapest_falsifier"),
            "what_would_flip_choice": ca.get("what_would_flip_choice"),
            "missing_critical_fields": ca.get("missing_critical_fields") or [],
            "hard_bound_conflicts": ca.get("hard_bound_conflicts") or [],
            "commit_sha256": (la.get("commit_sha256") or "")[:16],
        },
        "submission_2_tenth_man": {
            "choice": _remap(cb.get("choice"), sb),
            "confidence": cb.get("confidence"),
            "rationale": cb.get("rationale"),
            "cheapest_falsifier": cb.get("cheapest_falsifier"),
            "what_would_flip_choice": cb.get("what_would_flip_choice"),
            "missing_critical_fields": cb.get("missing_critical_fields") or [],
            "hard_bound_conflicts": cb.get("hard_bound_conflicts") or [],
            "commit_sha256": (lb.get("commit_sha256") or "")[:16],
        },
    }


def _execute_leg_c(hub, trio_id, leg_id, cfg, forbidden_literals, *, now_ep=None, runner_fn=None, rotation_update=None):
    """Execute Leg C (Independent Auditor): Phase C1 blind precheck BEFORE seeing A/B -> Phase C2 cross-audit -> joint reveal."""
    store = hub.s
    now_ep = time.time() if now_ep is None else float(now_ep)
    ts_c1 = iso_from_epoch(now_ep)

    t = store.one("SELECT * FROM blind_review_trios WHERE id=?", (trio_id,))
    lc = store.one("SELECT * FROM blind_review_legs WHERE id=?", (leg_id,))
    la = store.one("SELECT * FROM blind_review_legs WHERE trio_id=? AND leg='A'", (trio_id,))
    lb = store.one("SELECT * FROM blind_review_legs WHERE trio_id=? AND leg='B'", (trio_id,))
    if not t or not lc or not la or not lb or t["state"] != "C_PRECHECK_RUNNING":
        return {"status": "skipped"}

    packet = _json_loads(lc["packet_json"], {})
    seal_map = _json_loads(lc["seal_map_json"], {})
    c1_prompt = build_leg_prompt(packet, role_mode="auditor_precheck")

    # Fail-closed leak check on Phase C1 (must have ZERO A/B data and ZERO lore/paths/names!)
    lchk = scan_packet_for_leaks(
        {"packet": packet, "prompt": c1_prompt},
        role_mode="auditor_precheck",
        forbidden_literals=forbidden_literals,
    )
    if not lchk["ok"]:
        with store.tx():
            store.x("UPDATE blind_review_legs SET state='LEAK_BLOCKED', error=?, updated_at=? WHERE id=?",
                    (json.dumps(lchk["hits"][:8]), ts_c1, leg_id))
            _expire_trio_unscored(store, trio_id, "leg_c_precheck_leak_blocked", now_ep=now_ep)
        return {"status": "incomplete_unscored", "reason": "leg_c_precheck_leak_blocked"}

    store.x("UPDATE blind_review_legs SET state='RUNNING', started_at=?, pre_audit_packet_sha256=?, updated_at=? WHERE id=?",
            (ts_c1, lc["packet_sha256"], ts_c1, leg_id))

    # --- Phase C1: Blind independent evidence pre-check (STRICTLY BEFORE seeing A or B!) ---
    rc1, out1, err1, el1, iso1, acc1, mod1 = _run_provider_call(
        hub, lc["provider"], c1_prompt, leg="C1", trio_id=trio_id,
        timeout_s=cfg["timeout_seconds"], runner_fn=runner_fn,
    )
    c1_done_ep = now_ep if runner_fn is not None else time.time()
    ts_c1_done = iso_from_epoch(c1_done_ep)

    if rc1 != 0:
        st = "TIMED_OUT" if rc1 == -9 else "FAILED"
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state=?, error=?, elapsed_s=?, llm_calls=1, isolation_audit_json=?, "
                "account=?, model=?, updated_at=? WHERE id=?",
                (st, (err1 or f"C1 exit {rc1}")[:400], el1, json.dumps({"C1": iso1}), acc1, mod1, ts_c1_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_c_precheck_{st.lower()}", now_ep=c1_done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_c_precheck_{st.lower()}"}

    try:
        pre_commit = parse_leg_output(
            out1, role_mode="auditor_precheck",
            allowed_option_ids=list(seal_map.keys()),
            max_output_bytes=cfg["max_output_bytes"],
        )
    except ValueError as e:
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state='INVALID_OUTPUT', error=?, elapsed_s=?, llm_calls=1, "
                "isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
                (f"C1: {e}"[:400], el1, json.dumps({"C1": iso1}), acc1, mod1, ts_c1_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_c_precheck_invalid_output:{e}", now_ep=c1_done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_c_precheck_invalid_output:{e}"}

    pre_sha = _sha256_obj(pre_commit)
    c2_start_ep = max(c1_done_ep, now_ep)
    ts_c2_start = iso_from_epoch(c2_start_ep)
    with store.tx():
        cur_t = store.one("SELECT state FROM blind_review_trios WHERE id=?", (trio_id,))
        if not cur_t or cur_t["state"] != "C_PRECHECK_RUNNING":
            return {"status": "aborted_during_run"}
        store.x(
            "UPDATE blind_review_legs SET pre_audit_commit_sha256=?, pre_audit_commit_json=?, "
            "pre_audit_committed_at=?, audit_started_at=?, updated_at=? WHERE id=?",
            (pre_sha, json.dumps(pre_commit, ensure_ascii=False), ts_c1_done, ts_c2_start, ts_c2_start, leg_id),
        )
        store.x("UPDATE blind_review_trios SET state='C_AUDIT_RUNNING', updated_at=? WHERE id=?",
                (ts_c2_start, trio_id))
        _log_event(store, t["project"], "leg_c_precheck_committed", division=t["division"], trio_id=trio_id,
                   leg_id=leg_id, detail={"pre_audit_commit_sha256": pre_sha[:16]}, ts=ts_c1_done)

    # C-1830-1 hard gate: Phase C2 cross-audit MUST NOT run unless BOTH Leg A and Leg B are already COMMITTED!
    if la["state"] != "COMMITTED" or not la.get("commit_sha256") or lb["state"] != "COMMITTED" or not lb.get("commit_sha256"):
        with store.tx():
            _expire_trio_unscored(store, trio_id, "leg_c_audit_blocked_ab_uncommitted", now_ep=now_ep)
        return {"status": "incomplete_unscored", "reason": "leg_c_audit_blocked_ab_uncommitted"}

    # --- Phase C2: Cross-audit of A & B against frozen facts (ONLY AFTER A, B, C1 all committed!) ---
    bundle = _build_anonymized_audit_bundle(_json_loads(t["frozen_snapshot_json"], {}), la, lb, lc, pre_commit)
    c2_prompt = build_leg_prompt(packet, role_mode="auditor_cross_audit", audit_bundle=bundle)
    lchk2 = scan_packet_for_leaks(
        {"bundle": bundle, "prompt": c2_prompt},
        role_mode="auditor_cross_audit",
        forbidden_literals=forbidden_literals,
    )
    if not lchk2["ok"]:
        with store.tx():
            store.x("UPDATE blind_review_legs SET state='LEAK_BLOCKED', error=?, updated_at=? WHERE id=?",
                    (json.dumps(lchk2["hits"][:8]), ts_c2_start, leg_id))
            _expire_trio_unscored(store, trio_id, "leg_c_audit_leak_blocked", now_ep=c2_start_ep)
        return {"status": "incomplete_unscored", "reason": "leg_c_audit_leak_blocked"}

    rc2, out2, err2, el2, iso2, acc2, mod2 = _run_provider_call(
        hub, lc["provider"], c2_prompt, leg="C2", trio_id=trio_id,
        timeout_s=cfg["timeout_seconds"], runner_fn=runner_fn,
    )
    c2_done_ep = c2_start_ep if runner_fn is not None else time.time()
    ts_c2_done = iso_from_epoch(c2_done_ep)
    total_el = round(el1 + el2, 3)

    if rc2 != 0:
        st = "TIMED_OUT" if rc2 == -9 else "FAILED"
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state=?, error=?, elapsed_s=?, llm_calls=2, isolation_audit_json=?, "
                "account=?, model=?, updated_at=? WHERE id=?",
                (st, (err2 or f"C2 exit {rc2}")[:400], total_el, json.dumps({"C1": iso1, "C2": iso2}),
                 acc2, mod2, ts_c2_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_c_audit_{st.lower()}", now_ep=c2_done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_c_audit_{st.lower()}"}

    try:
        audit_commit = parse_leg_output(
            out2, role_mode="auditor_cross_audit",
            allowed_option_ids=list(seal_map.keys()),
            max_output_bytes=cfg["max_output_bytes"],
        )
    except ValueError as e:
        with store.tx():
            store.x(
                "UPDATE blind_review_legs SET state='INVALID_OUTPUT', error=?, elapsed_s=?, llm_calls=2, "
                "isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
                (f"C2: {e}"[:400], total_el, json.dumps({"C1": iso1, "C2": iso2}), acc2, mod2, ts_c2_done, leg_id),
            )
            _expire_trio_unscored(store, trio_id, f"leg_c_audit_invalid_output:{e}", now_ep=c2_done_ep)
        return {"status": "incomplete_unscored", "reason": f"leg_c_audit_invalid_output:{e}"}

    audit_sha = _sha256_obj(audit_commit)
    with store.tx():
        cur_t = store.one("SELECT state FROM blind_review_trios WHERE id=?", (trio_id,))
        if not cur_t or cur_t["state"] != "C_AUDIT_RUNNING":
            return {"status": "aborted_during_run"}
        store.x(
            "UPDATE blind_review_legs SET state='COMMITTED', commit_sha256=?, commit_json=?, committed_at=?, "
            "elapsed_s=?, llm_calls=2, isolation_audit_json=?, account=?, model=?, updated_at=? WHERE id=?",
            (audit_sha, json.dumps(audit_commit, ensure_ascii=False), ts_c2_done, total_el,
             json.dumps({"C1": iso1, "C2": iso2}), acc2, mod2, ts_c2_done, leg_id),
        )
        _log_event(store, t["project"], "leg_c_audit_committed", division=t["division"], trio_id=trio_id,
                   leg_id=leg_id, detail={"audit_commit_sha256": audit_sha[:16], "verdict": audit_commit["audit_verdict"]},
                   ts=ts_c2_done)

    # All 3 legs (A, B, C1+C2) committed -> execute joint commit-before-reveal!
    revealed = _joint_reveal_and_complete(store, trio_id, now_ep=c2_done_ep, rotation_update=rotation_update)
    return {"status": "completed_revealed", "trio": revealed}


def _dispatch_worker(trio_id, fn, *, sync=False):
    if sync:
        return fn()
    def _wrapped():
        try:
            fn()
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT_THREADS.pop(trio_id, None)
    th = threading.Thread(target=_wrapped, name=f"sb-blind-{trio_id}", daemon=True)
    with _INFLIGHT_LOCK:
        _INFLIGHT_THREADS[trio_id] = th
    th.start()
    return {"status": "dispatched_async", "trio_id": trio_id}


def _select_target_divisions(store, project, cfg):
    configured = list(cfg.get("divisions") or [])
    if configured:
        return configured
    rows = store.q(
        "SELECT slug FROM league_divisions WHERE project=? ORDER BY updated_at DESC, slug ASC",
        (project,),
    )
    return [r["slug"] for r in rows]


def _forbidden_literals_for_division(store, project, division):
    lits = {project, division}
    rows = store.q(
        "SELECT id, name, actor, receipt_path, job_id, attest_id, receipt_sha256, secondary_json "
        "FROM league_entries WHERE project=? AND division=?",
        (project, division),
    )
    for r in rows:
        for f in ("id", "name", "actor", "receipt_path", "job_id", "attest_id", "receipt_sha256"):
            if r.get(f):
                lits.add(str(r[f]).strip())
        sec = _json_loads(r.get("secondary_json"), {})
        for al in (sec.get("aliases") or []):
            if str(al).strip():
                lits.add(str(al).strip())
    return sorted(lits)


def tick(hub, project=None, *, dry_run=False, now_s=None, runner_fn=None, sync=False, ignore_opt_in=False, rng=None):
    """Deterministic Switchboard tick hook for paired/trio blind reviews (runs on `league.tick()`, ZERO new timers).

    - Default OFF everywhere (`enabled=0` -> 0 spawns).
    - Advances persisted pending trios across hub restarts:
      * Enforces exact `>= leg_b_delay_seconds` (600s default) before Leg B spawns.
      * Runs Leg C (C1 blind precheck -> C2 cross-audit -> joint reveal) after A & B commit.
      * Cancels pending trios if disabled, HALTed, or scope invalidated; expires partial trios unscored on timeout.
    - Latches unseen reversals across rebounds & cap exhaustion (recording `missed_due_to_cap`).
    - Reserves all 3 leg slots upfront via atomic SQLite CAS (`store.tx()`).
    """
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    ts_now = iso_from_epoch(now_ep)
    if not dry_run:
        ignore_opt_in = False
    use_sync = bool(sync or runner_fn is not None)

    if project:
        projs = [project]
    else:
        projs = [r["project"] for r in store.q("SELECT project FROM blind_review_config WHERE enabled=1")]
        # Also pick up any persisted active trios whose project was just disabled so they cancel cleanly!
        act_projs = [r["project"] for r in store.q(
            f"SELECT DISTINCT project FROM blind_review_trios WHERE state IN ({','.join('?' for _ in TRIO_ACTIVE_STATES)})",
            TRIO_ACTIVE_STATES,
        )]
        for ap in act_projs:
            if ap not in projs:
                projs.append(ap)

    halted = _is_fleet_halted(hub)
    results = []

    for proj in projs:
        cfg = get_config(store, proj)
        proj_res = {
            "schema": SCHEMA_VERSION,
            "project": proj,
            "enabled": cfg["enabled"],
            "dry_run": bool(dry_run),
            "halted": halted,
            "budget": budget_usage_24h(store, proj, cfg, now_ep=now_ep),
            "boundaries": dict(BOUNDARIES),
            "actions": [],
            "previews": [],
        }

        # --- Step 1: Advance, cancel, or expire any persisted active trio (survives hub restart!) ---
        active_rows = store.q(
            f"SELECT * FROM blind_review_trios WHERE project=? AND state IN ({','.join('?' for _ in TRIO_ACTIVE_STATES)}) "
            "ORDER BY created_at ASC",
            (proj,) + TRIO_ACTIVE_STATES,
        )
        for tr in active_rows:
            tid = tr["id"]
            st = tr["state"]

            # Cancellation gates: disabled, HALT, or scope invalidated
            if not cfg["enabled"]:
                if not dry_run:
                    cancel_trio(store, proj, tid, reason="disabled", actor="host", now_ep=now_ep)
                proj_res["actions"].append({"trio_id": tid, "action": "cancelled_disabled"})
                continue
            if halted:
                if not dry_run:
                    cancel_trio(store, proj, tid, reason="fleet_halt", actor="host", now_ep=now_ep)
                proj_res["actions"].append({"trio_id": tid, "action": "cancelled_fleet_halt"})
                continue
            scope_ok, scope_err = _scope_still_valid(store, tr)
            if not scope_ok:
                if not dry_run:
                    cancel_trio(store, proj, tid, reason=f"scope_invalidated:{scope_err}", actor="host", now_ep=now_ep)
                proj_res["actions"].append({"trio_id": tid, "action": f"cancelled_scope_invalidated:{scope_err}"})
                continue

            # Crash-recovery for running legs after hub restart (no live thread + exceeded timeout window)
            if st in ("A_RUNNING", "B_RUNNING", "C_PRECHECK_RUNNING", "C_AUDIT_RUNNING"):
                with _INFLIGHT_LOCK:
                    live = tid in _INFLIGHT_THREADS and _INFLIGHT_THREADS[tid].is_alive()
                upd_ep = epoch(tr["updated_at"]) or now_ep
                if not live and (now_ep - upd_ep) >= float(cfg["timeout_seconds"] + 30):
                    if not dry_run:
                        with store.tx():
                            _expire_trio_unscored(store, tid, f"interrupted_stale_{st.lower()}", now_ep=now_ep)
                    proj_res["actions"].append({"trio_id": tid, "action": "expired_stale_running"})
                else:
                    proj_res["actions"].append({"trio_id": tid, "action": f"in_flight:{st}"})
                continue

            # Pending Leg B after Leg A commit -> exact >= leg_b_delay_seconds (600s) gate!
            if st == "A_COMMITTED_WAITING_B":
                la = store.one("SELECT committed_at FROM blind_review_legs WHERE trio_id=? AND leg='A'", (tid,))
                a_ep = epoch((la or {}).get("committed_at")) or epoch(tr["updated_at"]) or now_ep
                due_ep = epoch(tr["leg_b_due_at"]) if tr.get("leg_b_due_at") else (a_ep + float(cfg["leg_b_delay_seconds"]))
                exp_ep = due_ep + float(cfg["leg_expiry_seconds"])

                if now_ep >= exp_ep:
                    if not dry_run:
                        with store.tx():
                            _expire_trio_unscored(store, tid, "leg_b_expired_before_start", now_ep=now_ep)
                    proj_res["actions"].append({"trio_id": tid, "action": "expired_unscored_leg_b_timeout"})
                    continue

                if now_ep < due_ep:
                    rem = round(due_ep - now_ep, 3)
                    proj_res["actions"].append({
                        "trio_id": tid, "action": "waiting_for_leg_b",
                        "remaining_seconds": rem, "leg_b_due_at": tr["leg_b_due_at"],
                    })
                    continue

                if dry_run:
                    proj_res["actions"].append({"trio_id": tid, "action": "would_spawn_leg_b", "skew_s": round(now_ep - a_ep, 3)})
                    continue

                # Atomic SQLite CAS: strictly ONE concurrent tick wins A_COMMITTED_WAITING_B -> B_RUNNING!
                skew_s = round(now_ep - a_ep, 3)
                won_b = False
                leg_b_id = ""
                with store.tx():
                    cur = store.x(
                        "UPDATE blind_review_trios SET state='B_RUNNING', temporal_skew_s=?, updated_at=? "
                        "WHERE id=? AND state='A_COMMITTED_WAITING_B'",
                        (skew_s, ts_now, tid),
                    )
                    if cur.rowcount == 1:
                        won_b = True
                        lb_row = store.one("SELECT id FROM blind_review_legs WHERE trio_id=? AND leg='B'", (tid,))
                        leg_b_id = lb_row["id"] if lb_row else ""
                        if not leg_b_id:
                            # Create Leg B packet & independent randomized seal_map now from EXACT SAME frozen_snapshot!
                            frozen = _json_loads(tr["frozen_snapshot_json"], {})
                            # Reconstruct slot_bindings from Leg A's seal_map so frozen slots match 1:1
                            la_full = store.one("SELECT seal_map_json FROM blind_review_legs WHERE trio_id=? AND leg='A'", (tid,))
                            sa_map = _json_loads((la_full or {}).get("seal_map_json"), {})
                            slot_bindings = sorted(sa_map.values(), key=lambda x: int(x.get("slot_idx", 0)))
                            pkt_b, seal_b, sha_b = render_leg_packet(
                                frozen, slot_bindings, role_mode="tenth_man_reviewer",
                                rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                            )
                            prov_b = _pick_leg_provider(cfg, 1)
                            leg_b_id = new_id("brleg")
                            ident_b = _make_identity("B", tid, prov_b)
                            store.x(
                                "INSERT INTO blind_review_legs("
                                "  id,trio_id,project,division,leg,role_mode,identity_id,state,"
                                "  packet_sha256,packet_json,seal_map_json,provider,created_at,updated_at"
                                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (leg_b_id, tid, proj, tr["division"], "B", "tenth_man_reviewer", ident_b,
                                 "PENDING", sha_b, _canon_json(pkt_b), _canon_json(seal_b), prov_b, ts_now, ts_now),
                            )
                            store.x("UPDATE blind_review_trios SET leg_b_id=? WHERE id=?", (leg_b_id, tid))
                        _log_event(store, proj, "leg_b_cas_won", division=tr["division"], trio_id=tid,
                                   leg_id=leg_b_id, detail={"temporal_skew_s": skew_s}, ts=ts_now)

                if won_b:
                    flits = _forbidden_literals_for_division(store, proj, tr["division"])
                    res_b = _dispatch_worker(
                        tid,
                        lambda _tid=tid, _lid=leg_b_id, _fl=flits: _execute_leg_b(
                            hub, _tid, _lid, cfg, _fl, now_ep=now_ep, runner_fn=runner_fn,
                        ),
                        sync=use_sync,
                    )
                    proj_res["actions"].append({"trio_id": tid, "action": "leg_b_executed", "result": res_b})
                else:
                    proj_res["actions"].append({"trio_id": tid, "action": "leg_b_cas_lost"})
                continue

            # Pending Leg C after both A and B committed -> Independent Auditor (C1 blind precheck -> C2 cross-audit)
            if st == "AB_COMMITTED_WAITING_C":
                lb = store.one("SELECT committed_at FROM blind_review_legs WHERE trio_id=? AND leg='B'", (tid,))
                b_ep = epoch((lb or {}).get("committed_at")) or epoch(tr["updated_at"]) or now_ep
                if now_ep >= b_ep + float(cfg["leg_expiry_seconds"]):
                    if not dry_run:
                        with store.tx():
                            _expire_trio_unscored(store, tid, "leg_c_expired_before_start", now_ep=now_ep)
                    proj_res["actions"].append({"trio_id": tid, "action": "expired_unscored_leg_c_timeout"})
                    continue

                if dry_run:
                    proj_res["actions"].append({"trio_id": tid, "action": "would_spawn_leg_c"})
                    continue

                won_c = False
                leg_c_id = ""
                with store.tx():
                    cur = store.x(
                        "UPDATE blind_review_trios SET state='C_PRECHECK_RUNNING', updated_at=? "
                        "WHERE id=? AND state='AB_COMMITTED_WAITING_C'",
                        (ts_now, tid),
                    )
                    if cur.rowcount == 1:
                        won_c = True
                        lc_row = store.one("SELECT id FROM blind_review_legs WHERE trio_id=? AND leg='C'", (tid,))
                        leg_c_id = lc_row["id"] if lc_row else ""
                        if not leg_c_id:
                            frozen = _json_loads(tr["frozen_snapshot_json"], {})
                            la_full = store.one("SELECT seal_map_json FROM blind_review_legs WHERE trio_id=? AND leg='A'", (tid,))
                            sa_map = _json_loads((la_full or {}).get("seal_map_json"), {})
                            slot_bindings = sorted(sa_map.values(), key=lambda x: int(x.get("slot_idx", 0)))
                            pkt_c, seal_c, sha_c = render_leg_packet(
                                frozen, slot_bindings, role_mode="auditor_precheck",
                                rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                            )
                            prov_c = _pick_leg_provider(cfg, 2)
                            leg_c_id = new_id("brleg")
                            ident_c = _make_identity("C", tid, prov_c)
                            store.x(
                                "INSERT INTO blind_review_legs("
                                "  id,trio_id,project,division,leg,role_mode,identity_id,state,"
                                "  packet_sha256,packet_json,seal_map_json,provider,created_at,updated_at"
                                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (leg_c_id, tid, proj, tr["division"], "C", "independent_auditor", ident_c,
                                 "PENDING", sha_c, _canon_json(pkt_c), _canon_json(seal_c), prov_c, ts_now, ts_now),
                            )
                            store.x("UPDATE blind_review_trios SET leg_c_id=? WHERE id=?", (leg_c_id, tid))
                        _log_event(store, proj, "leg_c_cas_won", division=tr["division"], trio_id=tid,
                                   leg_id=leg_c_id, ts=ts_now)

                if won_c:
                    flits = _forbidden_literals_for_division(store, proj, tr["division"])
                    try:
                        trio_obs = _json_loads(tr.get("interval_observations_json"), [])
                        snap_now = build_frozen_snapshot(store, proj, tr["division"], cfg, now_ep=now_ep)
                        # Preserve Trio's frozen start-interval observations so mid-trio mutations cannot erase the boundary!
                        merged_obs = []
                        seen_m = set()
                        for o in list(trio_obs) + list(snap_now["current_observations"]):
                            oid = o.get("obs_id")
                            if oid and oid not in seen_m:
                                seen_m.add(oid)
                                merged_obs.append(o)
                        rot_upd = {
                            "scope_key": tr.get("scope_key") or snap_now["scope_key"],
                            "interval_start_at": tr["created_at"],
                            "current_observations": merged_obs,
                            "material_values_now": snap_now["material_values_now"],
                        }
                    except Exception:
                        rot_upd = None
                    res_c = _dispatch_worker(
                        tid,
                        lambda _tid=tid, _lid=leg_c_id, _fl=flits, _ru=rot_upd: _execute_leg_c(
                            hub, _tid, _lid, cfg, _fl, now_ep=now_ep, runner_fn=runner_fn, rotation_update=_ru,
                        ),
                        sync=use_sync,
                    )
                    proj_res["actions"].append({"trio_id": tid, "action": "leg_c_executed", "result": res_c})
                else:
                    proj_res["actions"].append({"trio_id": tid, "action": "leg_c_cas_lost"})
                continue

        # Refresh budget after Step 1 (if an active trio is still running/waiting, <=1 active trio invariant blocks new start!).
        bstat = budget_usage_24h(store, proj, cfg, now_ep=now_ep)
        proj_res["budget"] = bstat
        if active_rows and bstat["active_trio_ids"]:
            results.append(proj_res)
            continue

        if not cfg["enabled"] and not ignore_opt_in:
            # In dry-run when disabled, still provide read-only snapshot + isolation preview with 0 spawns!
            if dry_run:
                for div_slug in _select_target_divisions(store, proj, cfg)[:3]:
                    try:
                        sb_doc = build_frozen_snapshot(store, proj, div_slug, cfg, now_ep=now_ep)
                    except LookupError:
                        continue
                    if len(sb_doc["frozen_snapshot"]["options"]) < 2:
                        continue
                    pkt_a, _sa, sha_a = render_leg_packet(
                        sb_doc["frozen_snapshot"], sb_doc["slot_bindings"],
                        role_mode="neutral_author", rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                    )
                    pkt_b, _sb, sha_b = render_leg_packet(
                        sb_doc["frozen_snapshot"], sb_doc["slot_bindings"],
                        role_mode="tenth_man_reviewer", rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                    )
                    pkt_c, _sc, sha_c = render_leg_packet(
                        sb_doc["frozen_snapshot"], sb_doc["slot_bindings"],
                        role_mode="auditor_precheck", rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                    )
                    leak_a = scan_packet_for_leaks(
                        {"packet": pkt_a, "prompt": build_leg_prompt(pkt_a, role_mode="neutral_author")},
                        role_mode="neutral_author", forbidden_literals=sb_doc["forbidden_literals"],
                    )
                    leak_b = scan_packet_for_leaks(
                        {"packet": pkt_b, "prompt": build_leg_prompt(pkt_b, role_mode="tenth_man_reviewer")},
                        role_mode="tenth_man_reviewer", forbidden_literals=sb_doc["forbidden_literals"],
                    )
                    leak_c = scan_packet_for_leaks(
                        {"packet": pkt_c, "prompt": build_leg_prompt(pkt_c, role_mode="auditor_precheck")},
                        role_mode="auditor_precheck", forbidden_literals=sb_doc["forbidden_literals"],
                    )
                    iso_preview = build_sealed_exec_spec(
                        _pick_leg_provider(cfg, 0), trio_id="dryrun", leg="A", prepare_dirs=False, hub=hub,
                    )["isolation_audit"]
                    proj_res["previews"].append({
                        "division": div_slug,
                        "option_count": len(sb_doc["frozen_snapshot"]["options"]),
                        "snapshot_sha256": sb_doc["snapshot_sha256"],
                        "leg_packet_sha256s": {"A": sha_a[:16], "B": sha_b[:16], "C1": sha_c[:16]},
                        "leak_scans": {"A": leak_a, "B": leak_b, "C1": leak_c},
                        "material_changes": sb_doc["material_changes"],
                        "tiny_ignored_changes": sb_doc["tiny_ignored_changes"],
                        "new_reversals": sb_doc["new_reversals"],
                        "latched_reversals": sb_doc["rotation"]["latched_reversals"],
                        "isolation_audit_preview": iso_preview,
                        "would_spawn": False,
                        "reason": "disabled_by_default_opt_in_required",
                    })
            results.append(proj_res)
            continue

        if halted:
            proj_res["actions"].append({"action": "skipped_fleet_halt"})
            results.append(proj_res)
            continue

        # --- Step 2: Evaluate candidate divisions for new 3-role trio ---
        for div_slug in _select_target_divisions(store, proj, cfg):
            try:
                snap_bundle = build_frozen_snapshot(store, proj, div_slug, cfg, now_ep=now_ep)
            except LookupError:
                continue
            if len(snap_bundle["frozen_snapshot"]["options"]) < 2:
                continue

            rot = snap_bundle["rotation"]
            # Latch any newly discovered reversals persistently (even across rebounds & cap exhaustion!)
            latched = list(rot["latched_reversals"] or [])
            seen_fps = list(rot["seen_reversal_fps"] or [])
            if snap_bundle["new_reversals"]:
                for rv in snap_bundle["new_reversals"]:
                    if rv["fingerprint"] not in seen_fps:
                        seen_fps.append(rv["fingerprint"])
                        latched.append(rv)
                rot["latched_reversals"] = latched
                rot["seen_reversal_fps"] = seen_fps[-200:]
                if not dry_run:
                    with store.tx():
                        _save_rotation_row(store, rot, ts=ts_now)
                        _log_event(store, proj, "reversal_latched", division=div_slug,
                                   detail={"count": len(snap_bundle["new_reversals"]),
                                           "reversals": snap_bundle["new_reversals"]}, ts=ts_now)

            has_latched_reversal = len(latched) > 0
            all_latched_prov = has_latched_reversal and all(bool(rv.get("provisional")) for rv in latched)

            # Cadence evaluation (strictly material deltas only — tiny <= floor deltas NEVER reset plateau!)
            last_trio = store.one(
                "SELECT created_at, revealed_at, state FROM blind_review_trios "
                "WHERE project=? AND division=? AND state IN ('COMPLETED_REVEALED','INCOMPLETE_UNSCORED') "
                "ORDER BY created_at DESC LIMIT 1",
                (proj, div_slug),
            )
            last_ep = epoch((last_trio or {}).get("created_at"))
            eff_int_h = compute_effective_interval_hours(cfg, snap_bundle["material_changes"])
            cadence_due = (last_ep is None) or ((now_ep - last_ep) >= eff_int_h * 3600.0)
            state_changed_materially = (
                (not rot["last_revealed_fingerprint"])
                or (snap_bundle["material_changes"] > 0)
                or (snap_bundle["state_fingerprint"] != rot["last_revealed_fingerprint"] and snap_bundle["tiny_ignored_changes"] == 0)
            )

            trigger_kind = None
            trigger_reason = ""
            if has_latched_reversal:
                trigger_kind = "provisional_u_reversal" if all_latched_prov else "reversal"
                trigger_reason = f"latched_reversals={len(latched)}"
            elif cadence_due and state_changed_materially:
                trigger_kind = "cadence"
                trigger_reason = f"material_changes={snap_bundle['material_changes']} eff_interval_h={eff_int_h:g}"
            else:
                reason = "tiny_delta_ignored_plateau_not_reset" if (snap_bundle["tiny_ignored_changes"] > 0 and snap_bundle["material_changes"] == 0) else (
                    "no_material_change" if not state_changed_materially else "cadence_not_due"
                )
                proj_res["previews"].append({
                    "division": div_slug, "would_spawn": False, "reason": reason,
                    "material_changes": snap_bundle["material_changes"],
                    "tiny_ignored_changes": snap_bundle["tiny_ignored_changes"],
                    "effective_interval_h": eff_int_h,
                })
                continue

            is_reversal_trigger = trigger_kind in ("reversal", "provisional_u_reversal")
            if is_reversal_trigger and not bstat["can_start_reversal"]:
                # Cap exhausted -> KEEP latched reversal persisted & explicitly log missed_due_to_cap!
                if not dry_run:
                    with store.tx():
                        rot["missed_due_to_cap_count"] = int(rot["missed_due_to_cap_count"] or 0) + 1
                        rot["missed_due_to_cap_log"] = list(rot["missed_due_to_cap_log"] or []) + [{
                            "at": ts_now, "trigger_kind": trigger_kind,
                            "latched_ids": [rv["id"] for rv in latched],
                            "legs_used_24h": bstat["legs_used_24h"],
                            "effective_leg_cap_24h": bstat["effective_leg_cap_24h"],
                        }]
                        _save_rotation_row(store, rot, ts=ts_now)
                        _log_event(store, proj, "missed_due_to_cap", division=div_slug, detail={
                            "trigger_kind": trigger_kind,
                            "latched_ids": [rv["id"] for rv in latched],
                            "legs_used_24h": bstat["legs_used_24h"],
                            "effective_leg_cap_24h": bstat["effective_leg_cap_24h"],
                        }, ts=ts_now)
                proj_res["actions"].append({
                    "division": div_slug, "action": "missed_due_to_cap",
                    "trigger_kind": trigger_kind, "latched_reversals": [rv["id"] for rv in latched],
                })
                continue

            if (not is_reversal_trigger) and not bstat["can_start_routine"]:
                reason = (
                    "reserved_slot_preserved_for_reversal"
                    if bstat["can_start_reversal"]
                    else "daily_cap_exhausted"
                )
                proj_res["actions"].append({
                    "division": div_slug, "action": reason, "trigger_kind": trigger_kind,
                })
                continue

            if dry_run:
                pkt_a, _sa, sha_a = render_leg_packet(
                    snap_bundle["frozen_snapshot"], snap_bundle["slot_bindings"],
                    role_mode="neutral_author", rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
                )
                leak_a = scan_packet_for_leaks(
                    {"packet": pkt_a, "prompt": build_leg_prompt(pkt_a, role_mode="neutral_author")},
                    role_mode="neutral_author", forbidden_literals=snap_bundle["forbidden_literals"],
                )
                proj_res["previews"].append({
                    "division": div_slug, "would_spawn": bool(leak_a["ok"]),
                    "trigger_kind": trigger_kind, "trigger_reason": trigger_reason,
                    "snapshot_sha256": snap_bundle["snapshot_sha256"],
                    "leg_a_packet_sha256": sha_a[:16], "leak_scan_a": leak_a,
                })
                continue

            # Atomic SQLite CAS: reserve ALL 3 leg slots upfront + enforce <=1 active trio per project!
            trio_id = new_id("br")
            leg_a_id = new_id("brleg")
            prov_a = _pick_leg_provider(cfg, 0)
            ident_a = _make_identity("A", trio_id, prov_a)
            pkt_a, seal_a, sha_a = render_leg_packet(
                snap_bundle["frozen_snapshot"], snap_bundle["slot_bindings"],
                role_mode="neutral_author", rng=rng, max_packet_bytes=cfg["max_packet_bytes"],
            )
            won_pair = False
            with store.tx():
                b_recheck = budget_usage_24h(store, proj, cfg, now_ep=now_ep)
                allowed_now = b_recheck["can_start_reversal"] if is_reversal_trigger else b_recheck["can_start_routine"]
                if allowed_now and not b_recheck["active_trio_ids"]:
                    store.x(
                        "INSERT INTO blind_review_trios("
                        "  id,project,division,state,trigger_kind,trigger_reason,provisional,"
                        "  movement_count,effective_interval_h,state_fingerprint,scope_key,"
                        "  snapshot_sha256,frozen_snapshot_json,interval_observations_json,source_producers_json,"
                        "  incumbent_ref_hidden,reserved_legs,leg_a_id,latched_reversal_ids_json,"
                        "  created_at,updated_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            trio_id, proj, div_slug, "A_RUNNING", trigger_kind, trigger_reason,
                            int(all_latched_prov or snap_bundle["has_provisional"]),
                            int(snap_bundle["material_changes"]), float(eff_int_h),
                            snap_bundle["state_fingerprint"], snap_bundle["scope_key"],
                            snap_bundle["snapshot_sha256"], _canon_json(snap_bundle["frozen_snapshot"]),
                            json.dumps(snap_bundle["current_observations"], ensure_ascii=False),
                            json.dumps(snap_bundle["source_producers"]),
                            snap_bundle["incumbent_ref_hidden"], LEGS_PER_REVIEW, leg_a_id,
                            json.dumps([rv["id"] for rv in latched]),
                            ts_now, ts_now,
                        ),
                    )
                    store.x(
                        "INSERT INTO blind_review_legs("
                        "  id,trio_id,project,division,leg,role_mode,identity_id,state,"
                        "  packet_sha256,packet_json,seal_map_json,provider,created_at,updated_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            leg_a_id, trio_id, proj, div_slug, "A", "neutral_author", ident_a,
                            "PENDING", sha_a, _canon_json(pkt_a), _canon_json(seal_a), prov_a,
                            ts_now, ts_now,
                        ),
                    )
                    _log_event(store, proj, "trio_started_cas", division=div_slug, trio_id=trio_id,
                               leg_id=leg_a_id, detail={"trigger_kind": trigger_kind, "reserved_legs": LEGS_PER_REVIEW},
                               ts=ts_now)
                    won_pair = True

            if won_pair:
                res_a = _dispatch_worker(
                    trio_id,
                    lambda _tid=trio_id, _lid=leg_a_id, _sb=snap_bundle: _execute_leg_a(
                        hub, _tid, _lid, cfg, _sb, now_ep=now_ep, runner_fn=runner_fn,
                    ),
                    sync=use_sync,
                )
                proj_res["actions"].append({"trio_id": trio_id, "division": div_slug, "action": "leg_a_executed", "result": res_a})
                break  # Strictly <= 1 active trio per project!
            else:
                proj_res["actions"].append({"division": div_slug, "action": "start_cas_lost"})

        results.append(proj_res)

    return {"schema": SCHEMA_VERSION, "dry_run": bool(dry_run), "results": results}


# ---------- Query / Read Views ----------

def _trio_view(store, row, *, include_packets=False):
    legs = store.q("SELECT * FROM blind_review_legs WHERE trio_id=? ORDER BY leg ASC", (row["id"],))
    revealed = (row["state"] == "COMPLETED_REVEALED")
    leg_views = []
    for lr in legs:
        lv = {
            "id": lr["id"],
            "leg": lr["leg"],
            "role_mode": lr["role_mode"],
            "identity_id": lr["identity_id"],
            "state": lr["state"],
            "provider": lr["provider"],
            "model": lr["model"],
            "account": lr["account"],
            "packet_sha256": lr["packet_sha256"],
            "pre_audit_commit_sha256": lr["pre_audit_commit_sha256"],
            "pre_audit_committed_at": lr["pre_audit_committed_at"],
            "audit_started_at": lr["audit_started_at"],
            "commit_sha256": lr["commit_sha256"],
            "committed_at": lr["committed_at"],
            "started_at": lr["started_at"],
            "elapsed_s": lr["elapsed_s"],
            "llm_calls": lr["llm_calls"],
            "isolation_audit": _json_loads(lr["isolation_audit_json"], {}),
            "error": lr["error"],
        }
        # Strict commit-before-reveal visibility: NEVER expose unsealed_choice or leg_outcome before COMPLETED_REVEALED!
        if revealed:
            lv["unsealed_choice"] = lr["unsealed_choice"]
            lv["leg_outcome"] = lr["leg_outcome"]
            lv["revealed_at"] = lr["revealed_at"]
        if include_packets:
            lv["packet"] = _json_loads(lr["packet_json"], {})
        leg_views.append(lv)

    return {
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "state": row["state"],
        "trigger_kind": row["trigger_kind"],
        "trigger_reason": row["trigger_reason"],
        "provisional": bool(row["provisional"]),
        "movement_count": int(row["movement_count"] or 0),
        "effective_interval_h": float(row["effective_interval_h"] or 0.0),
        "state_fingerprint": row["state_fingerprint"],
        "scope_key": row["scope_key"],
        "snapshot_sha256": row["snapshot_sha256"],
        "reserved_legs": int(row["reserved_legs"] or LEGS_PER_REVIEW),
        "leg_b_due_at": row["leg_b_due_at"],
        "temporal_skew_s": row["temporal_skew_s"],
        "latched_reversal_ids": _json_loads(row["latched_reversal_ids_json"], []),
        "comparison_outcome": row["comparison_outcome"] if revealed else "UNSCORED",
        "revealed_at": row["revealed_at"] if revealed else "",
        "reveal": _json_loads(row["reveal_json"], {}) if revealed else {},
        "cancel_reason": row["cancel_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "legs": leg_views,
        "review_only": True,
        "permission_to_act": False,
    }


def get_trio(store, project, trio_id, *, include_packets=False):
    ensure_schema(store)
    row = store.one("SELECT * FROM blind_review_trios WHERE id=? AND project=?", (trio_id, project))
    if not row:
        raise LookupError(f"blind review trio {trio_id!r} not found in project {project!r}")
    return _trio_view(store, row, include_packets=include_packets)


def status_view(store, project, *, limit=10):
    """Project-scoped blind review status, config, 24h budget, rotations, and recent trios."""
    ensure_schema(store)
    cfg = get_config(store, project)
    bstat = budget_usage_24h(store, project, cfg)
    trios = store.q(
        "SELECT * FROM blind_review_trios WHERE project=? ORDER BY created_at DESC LIMIT ?",
        (project, max(1, min(int(limit or 10), 50))),
    )
    rots = store.q("SELECT * FROM blind_review_rotations WHERE project=? ORDER BY division ASC", (project,))
    events = store.q(
        "SELECT * FROM blind_review_events WHERE project=? ORDER BY created_at DESC LIMIT 20",
        (project,),
    )
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "config": cfg,
        "budget": bstat,
        "boundaries": dict(BOUNDARIES),
        "trios": [_trio_view(store, r) for r in trios],
        "rotations": [
            {
                "division": r["division"],
                "scope_key": r["scope_key"],
                "prev_interval_start_at": r["prev_interval_start_at"],
                "prev_interval_end_at": r["prev_interval_end_at"],
                "last_revealed_trio_id": r["last_revealed_trio_id"],
                "latched_reversals": _json_loads(r["latched_reversals_json"], []),
                "missed_due_to_cap_count": int(r["missed_due_to_cap_count"] or 0),
                "missed_due_to_cap_log": _json_loads(r["missed_due_to_cap_log_json"], [])[-5:],
            }
            for r in rots
        ],
        "recent_events": [
            {
                "id": e["id"], "division": e["division"], "trio_id": e["trio_id"],
                "leg_id": e["leg_id"], "kind": e["kind"],
                "detail": _json_loads(e["detail_json"], {}), "created_at": e["created_at"],
            }
            for e in events
        ],
    }
